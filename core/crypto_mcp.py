"""Read-only crypto analysis through native quantitative code and MCP servers."""

from __future__ import annotations

import atexit
import json
import logging
import math
import os
import queue
import re
import shutil
import subprocess
import threading
from collections import deque
from pathlib import Path
from typing import Any

from core.output_paths import EXTERNAL_WORKSPACE_ROOT
from core.security_guard import validate_command_not_private, validate_not_private

_SYMBOL = {
    "type": "STRING",
    "description": "Exchange symbol, for example BTCUSDT.",
}
_MAX_TOOL_RESULT_CHARS = 24_000
_LOG = logging.getLogger(__name__)
_TICKERS = {
    "type": "ARRAY",
    "items": {"type": "STRING"},
    "description": "Ticker symbols, for example BTC, ETH, or SOL.",
}

_BINDINGS: dict[str, dict[str, Any]] = {
    "get_crypto_candles": {
        "server": "native",
        "tool": "fetch_ohlcv",
        "native_kind": "candles",
        "timeframe": "1h",
        "description": "Fetch raw hourly OHLCV price candles for a crypto pair using live market data.",
        "properties": {"symbol": _SYMBOL},
    },
    "get_crypto_indicators": {
        "server": "native",
        "tool": "calculate_indicators",
        "native_kind": "indicators",
        "description": "Fetch live technical indicator values, including RSI and MACD, for crypto tickers.",
        "properties": {"tickers": _TICKERS},
    },
    "get_crypto_scalp_setup": {
        "server": "native",
        "tool": "build_scalp_trade_evaluation",
        "native_kind": "scalp_setup",
        "description": (
            "Calculate a 1m/15m scalp scenario only when 1h and 4h trend alignment "
            "confirms the direction and confidence is at least 70/100. Conflicts "
            "return no actionable entry, stop, or target levels."
        ),
        "properties": {
            "symbol": _SYMBOL,
            "profit_target_usd": {
                "type": "NUMBER",
                "description": "Optional gross profit target in USD, such as 15 or 20.",
            },
        },
        "required_properties": ["symbol"],
    },
    "get_crypto_intraday_analysis": {
        "server": "native",
        "tool": "build_live_trade_advisory",
        "native_kind": "trade_advisory",
        "description": (
            "Evaluate an intraday trade using 4h/1h EMA-SMA trend alignment, "
            "15m execution indicators, volume and live order-book depth. "
            "Returns levels only when all timeframe directions align and the "
            "weighted confidence is at least 75/100."
        ),
        "properties": {"symbol": _SYMBOL},
        "required_properties": ["symbol"],
    },
    "get_smc_analysis": {
        "server": "native",
        "tool": "analyze_market_structure",
        "native_kind": "smc_analysis",
        "description": (
            "Analyze confirmed market structure, unmitigated order blocks and fair value gaps, "
            "equal-high/low liquidity pools and sweeps, top-10 volume OBI, candle-estimated "
            "CVD, ATR/volatility regime, and gated buffered structural targets. For 15m "
            "and lower, trade scenarios require aligned 1h and 4h structure; lower-timeframe "
            "stops use the 15m ATR."
        ),
        "properties": {
            "symbol": _SYMBOL,
            "timeframe": {
                "type": "STRING",
                "description": "CCXT timeframe, for example 15m or 1h.",
            },
            "limit": {
                "type": "INTEGER",
                "description": "Historical candle count, between 52 and 1000.",
            },
            "swing_window": {
                "type": "INTEGER",
                "description": "Confirmed swing-fractal half-width, from 1 to 10 candles.",
            },
            "equal_tolerance_pct": {
                "type": "NUMBER",
                "description": "Relative tolerance for equal highs/lows, from 0 to 0.02.",
            },
        },
        "required_properties": ["symbol"],
    },
    "analyze_chart_screenshot": {
        "server": "native",
        "tool": "analyze_current_chart_image",
        "native_kind": "chart_screenshot",
        "description": (
            "Capture the current screen in memory and extract chart candle geometry, "
            "pixel swing points, and numeric levels only when the chart scale can be read."
        ),
        "properties": {},
        "required_properties": [],
    },
    "crypto_long_term_signals": {
        "server": "trading-signals-mcp",
        "tool": "fetchLongTermSignals",
        "description": "Read-only 1-hour crypto signals with RSI, ATR, MACD, trend and recent candles.",
        "properties": {"symbol": _SYMBOL},
    },
    "crypto_short_term_signals": {
        "server": "trading-signals-mcp",
        "tool": "fetchShortTermSignals",
        "description": "Read-only 15-minute crypto signals with technical indicators and volume trends.",
        "properties": {"symbol": _SYMBOL},
    },
    "crypto_swing_term_signals": {
        "server": "trading-signals-mcp",
        "tool": "fetchSwingTermSignals",
        "description": "Read-only 30-minute crypto trend and indicator analysis.",
        "properties": {"symbol": _SYMBOL},
    },
    "crypto_micro_term_signals": {
        "server": "trading-signals-mcp",
        "tool": "fetchMicroTermSignals",
        "description": "Read-only 1-minute crypto signals and fast indicators.",
        "properties": {"symbol": _SYMBOL},
    },
    "crypto_volume_analysis": {
        "server": "trading-signals-mcp",
        "tool": "fetchVolumeData",
        "description": "Read-only crypto volume, pivot, liquidity and indicator analysis.",
        "properties": {"symbol": _SYMBOL},
    },
    "crypto_trend_slope": {
        "server": "trading-signals-mcp",
        "tool": "fetchSlopeData",
        "description": "Read-only crypto price and volume slope analysis.",
        "properties": {"symbol": _SYMBOL},
    },
    "crypto_order_book": {
        "server": "trading-signals-mcp",
        "tool": "fetchBookData",
        "description": "Read-only crypto order-book depth, spread and liquidity analysis.",
        "properties": {"symbol": _SYMBOL},
    },
    "crypto_hourly_candles": {
        "server": "native",
        "tool": "fetch_ohlcv",
        "native_kind": "candles",
        "timeframe": "1h",
        "description": "Fetch recent hourly OHLCV candles for a crypto symbol.",
        "properties": {"symbol": _SYMBOL},
    },
    "crypto_15m_candles": {
        "server": "native",
        "tool": "fetch_ohlcv",
        "native_kind": "candles",
        "timeframe": "15m",
        "description": "Fetch recent 15-minute OHLCV candles for a crypto symbol.",
        "properties": {"symbol": _SYMBOL},
    },
    "crypto_30m_candles": {
        "server": "native",
        "tool": "fetch_ohlcv",
        "native_kind": "candles",
        "timeframe": "30m",
        "description": "Fetch recent 30-minute OHLCV candles for a crypto symbol.",
        "properties": {"symbol": _SYMBOL},
    },
    "crypto_1m_candles": {
        "server": "native",
        "tool": "fetch_ohlcv",
        "native_kind": "candles",
        "timeframe": "1m",
        "description": "Fetch recent 1-minute OHLCV candles for a crypto symbol.",
        "properties": {"symbol": _SYMBOL},
    },
    "crypto_indicators": {
        "server": "native",
        "tool": "calculate_indicators",
        "native_kind": "indicators",
        "description": "Read-only RSI, MACD and other technical indicators for crypto tickers.",
        "properties": {"tickers": _TICKERS},
    },
    "crypto_multi_timeframe": {
        "server": "mcp-technical-analysis",
        "tool": "get_Multitimeframe",
        "description": "Read-only multi-timeframe crypto trend alignment.",
        "properties": {"tickers": _TICKERS},
    },
    "crypto_market_volume": {
        "server": "mcp-technical-analysis",
        "tool": "get_volume_analysis",
        "description": "Read-only crypto volume analysis and market activity.",
        "properties": {"tickers": _TICKERS},
    },
    "crypto_orderbook_depth": {
        "server": "mcp-technical-analysis",
        "tool": "get_orderbook_depth",
        "description": "Read-only L2 crypto order book depth and liquidity zones.",
        "properties": {"tickers": _TICKERS},
    },
    "crypto_market_structure": {
        "server": "mcp-technical-analysis",
        "tool": "get_market_structure",
        "description": "Read-only crypto market structure analysis.",
        "properties": {"tickers": _TICKERS},
    },
    "crypto_market_regime": {
        "server": "mcp-technical-analysis",
        "tool": "get_market_regime",
        "description": "Read-only classification of crypto markets as trending, choppy or neutral.",
        "properties": {"tickers": _TICKERS},
    },
    "crypto_candlestick_patterns": {
        "server": "mcp-technical-analysis",
        "tool": "get_candlestick_patterns",
        "description": "Read-only crypto candlestick pattern detection.",
        "properties": {"tickers": _TICKERS},
    },
    "crypto_divergence": {
        "server": "mcp-technical-analysis",
        "tool": "get_divergence",
        "description": "Read-only crypto RSI divergence analysis.",
        "properties": {"tickers": _TICKERS},
    },
    "crypto_liquidation_levels": {
        "server": "mcp-technical-analysis",
        "tool": "get_liquidation_levels",
        "description": "Read-only crypto liquidation levels and heatmap data.",
        "properties": {"tickers": _TICKERS},
    },
}


class MCPProtocolError(RuntimeError):
    """Raised when an MCP server fails to complete a protocol operation."""


class MCPStdioClient:
    """Small synchronous JSON-RPC client for an MCP stdio server."""

    def __init__(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        timeout: float = 30,
        popen: Any = subprocess.Popen,
        verbose: bool | None = None,
    ) -> None:
        if not command or any(not isinstance(part, str) or not part for part in command):
            raise ValueError("MCP command must be a non-empty list of strings.")
        validate_command_not_private(command)
        safe_cwd = None
        if cwd:
            guarded_cwd = validate_not_private(cwd)
            # Keep the private-path guard ahead of filesystem checks, but never
            # pass a missing path or regular file to CreateProcess as `cwd`.
            if os.path.isdir(guarded_cwd):
                safe_cwd = guarded_cwd
        environment = {
            key: value
            for key, value in os.environ.items()
            if key.casefold() in {
                "path", "systemroot", "windir", "temp", "tmp",
                "userprofile", "appdata", "localappdata", "programdata",
                "comspec", "home",
            }
        }
        environment.update({
            "AGENT_WALLET_PRIVATE_KEY": "",
            "MAIN_WALLET_ADDRESS": "",
            "MEM0_API_KEY": "",
            "MEM0_USER_ID": "",
            "MCP_TRANSPORT": "stdio",
        })
        launch = command
        if os.name == "nt":
            executable = shutil.which(command[0]) or command[0]
            launch = [executable, *command[1:]]
            if executable.casefold().endswith((".cmd", ".bat")):
                launch = [
                    os.environ.get("COMSPEC", "cmd.exe"),
                    "/d", "/s", "/c",
                    subprocess.list2cmdline(launch),
                ]
        self._timeout = timeout
        self._verbose = (
            os.environ.get("JARVIS_MCP_TRACE", "").strip().casefold()
            in {"1", "true", "yes", "on"}
            if verbose is None else bool(verbose)
        )
        self._launch = launch
        self._cwd = str(safe_cwd) if safe_cwd else None
        self._environment = environment
        self._popen = popen
        self._responses: queue.Queue[str | None] = queue.Queue()
        self._lock = threading.RLock()
        self._next_id = 1
        self._available_tools: set[str] = set()
        self._stderr_tail: deque[str] = deque(maxlen=200)
        self._stderr_lock = threading.Lock()
        self._start_process()
        try:
            self._initialize()
        except Exception as exc:
            self.close()
            if isinstance(exc, MCPProtocolError):
                exc.diagnostics = self.diagnostics()
            raise

    def _start_process(self) -> None:
        self._responses = queue.Queue()
        self._process = self._popen(
            self._launch,
            cwd=self._cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=self._environment,
        )
        self._reader = threading.Thread(
            target=self._read_stdout,
            args=(self._process.stdout, self._responses),
            name="jarvis-mcp-stdout",
            daemon=True,
        )
        self._reader.start()
        self._stderr_reader = threading.Thread(
            target=self._read_stderr,
            args=(self._process.stderr,),
            name="jarvis-mcp-stderr",
            daemon=True,
        )
        self._stderr_reader.start()

    def _initialize(self) -> None:
        self._request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "JARVIS 5.0", "version": "1.0"},
        })
        self._notify("notifications/initialized")

    def _read_stderr(self, stream: Any) -> None:
        if stream is None:
            return
        try:
            for line in stream:
                diagnostic = line.rstrip("\r\n")
                with self._stderr_lock:
                    self._stderr_tail.append(diagnostic)
                # MCP servers must keep protocol data on stdout. Preserve their
                # diagnostics on JARVIS's stderr without blocking the pipe.
                if self._verbose:
                    _LOG.error("[MCP STDERR pid=%s] %s", self._process.pid, diagnostic)
                else:
                    _LOG.debug("MCP server stderr: %s", diagnostic)
        except (OSError, ValueError):
            _LOG.debug("MCP server stderr stream closed.")

    def _read_stdout(
        self,
        stream: Any,
        responses: queue.Queue[str | None],
    ) -> None:
        try:
            if stream is None:
                return
            for line in stream:
                responses.put(line)
        finally:
            responses.put(None)

    def _notify(self, method: str, params: dict | None = None) -> None:
        if self._process.poll() is not None or self._process.stdin is None:
            raise MCPProtocolError("MCP server process has exited.")
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        payload = json.dumps(message, ensure_ascii=False)
        if self._verbose:
            _LOG.error("[MCP -> pid=%s] %s", self._process.pid, payload)
        self._process.stdin.write(payload + "\n")
        self._process.stdin.flush()

    def _request(self, method: str, params: dict | None = None) -> dict:
        with self._lock:
            if self._process.poll() is not None or self._process.stdin is None:
                raise MCPProtocolError("MCP server process has exited.")
            request_id = self._next_id
            self._next_id += 1
            message: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
            }
            if params is not None:
                message["params"] = params
            payload = json.dumps(message, ensure_ascii=False)
            if self._verbose:
                _LOG.error("[MCP -> pid=%s] %s", self._process.pid, payload)
            self._process.stdin.write(payload + "\n")
            self._process.stdin.flush()
            while True:
                try:
                    line = self._responses.get(timeout=self._timeout)
                except queue.Empty as exc:
                    raise TimeoutError(
                        f"MCP request {method} timed out."
                    ) from exc
                if line is None:
                    returncode = self._process.poll()
                    if returncode is None:
                        try:
                            returncode = self._process.wait(timeout=0.5)
                        except subprocess.TimeoutExpired:
                            returncode = self._process.poll()
                    message = (
                        f"MCP server closed its output (exit code {returncode})."
                    )
                    if self._verbose:
                        _LOG.error("[MCP EOF pid=%s exit=%s]", self._process.pid, returncode)
                    raise MCPProtocolError(message)
                raw_frame = line.rstrip("\r\n")
                if self._verbose:
                    _LOG.error("[MCP <- pid=%s] %s", self._process.pid, raw_frame)
                try:
                    response = json.loads(raw_frame)
                except json.JSONDecodeError as exc:
                    # Third-party launchers and dependencies sometimes print
                    # startup banners to stdout. Such lines are not protocol
                    # messages; ignore them rather than desynchronizing the
                    # request/response stream.
                    if self._verbose:
                        _LOG.error("[MCP STDOUT DIAGNOSTIC pid=%s] %s", self._process.pid, raw_frame)
                    else:
                        _LOG.warning(
                            "Ignoring non-JSON output from MCP server: %s",
                            raw_frame.strip()[:300],
                        )
                    continue
                if not isinstance(response, dict) or response.get("jsonrpc") != "2.0":
                    if self._verbose:
                        _LOG.error("[MCP INVALID FRAME pid=%s] %s", self._process.pid, raw_frame)
                    else:
                        _LOG.warning(
                            "Ignoring non-JSON-RPC output from MCP server: %s",
                            raw_frame.strip()[:300],
                        )
                    continue
                if response.get("id") != request_id:
                    continue
                if "error" in response:
                    error = response["error"]
                    if self._verbose:
                        _LOG.error("[MCP JSON-RPC ERROR FRAME] %s", raw_frame)
                    raise MCPProtocolError(
                        f"MCP {method} failed: {error.get('message', 'unknown error')}; "
                        f"raw frame: {raw_frame}"
                    )
                result = response.get("result")
                if not isinstance(result, dict):
                    raise MCPProtocolError(f"MCP {method} returned no result object.")
                return result

    def diagnostics(self) -> dict[str, Any]:
        """Return local process status and the bounded stderr tail."""
        for reader_name in ("_reader", "_stderr_reader"):
            reader = getattr(self, reader_name, None)
            if reader is not None and reader is not threading.current_thread():
                reader.join(timeout=0.25)
        with self._stderr_lock:
            stderr = list(self._stderr_tail)
        return {
            "pid": getattr(self._process, "pid", None),
            "exit_code": self._process.poll(),
            "stderr_tail": stderr,
        }

    def _restart(self) -> None:
        self._stop_process()
        self._available_tools.clear()
        self._start_process()
        self._initialize()

    def _stop_process(self) -> None:
        process = getattr(self, "_process", None)
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        for reader_name in ("_reader", "_stderr_reader"):
            reader = getattr(self, reader_name, None)
            if reader is not None and reader is not threading.current_thread():
                reader.join(timeout=0.25)

    def _ensure_healthy(self) -> None:
        """Probe with MCP ping and recover one time before data requests."""
        with self._lock:
            try:
                if self._process.poll() is not None:
                    raise MCPProtocolError("MCP server process has exited.")
                self._request("ping", {})
            except (MCPProtocolError, TimeoutError, OSError):
                _LOG.warning("MCP server health probe failed; restarting child.")
                try:
                    self._restart()
                    self._request("ping", {})
                except Exception as exc:
                    self._stop_process()
                    raise MCPProtocolError(
                        f"MCP server could not recover after health probe: {type(exc).__name__}."
                    ) from exc

    def call_tool(self, name: str, arguments: dict) -> str:
        self._ensure_healthy()
        if not self._available_tools:
            result = self._request("tools/list", {})
            tools = result.get("tools", [])
            if not isinstance(tools, list):
                raise MCPProtocolError("MCP tools/list returned an invalid tool list.")
            self._available_tools = {
                tool.get("name")
                for tool in tools
                if isinstance(tool, dict) and isinstance(tool.get("name"), str)
            }
        if name not in self._available_tools:
            raise MCPProtocolError(f"MCP server does not expose allowed tool '{name}'.")
        result = self._request("tools/call", {
            "name": name,
            "arguments": arguments,
        })
        if result.get("isError") is True:
            raise MCPProtocolError(f"MCP tool '{name}' returned an error.")
        structured = result.get("structuredContent")
        if structured is not None:
            return json.dumps(structured, ensure_ascii=False)
        content = result.get("content", [])
        if not isinstance(content, list):
            raise MCPProtocolError(f"MCP tool '{name}' returned invalid content.")
        text = "\n".join(
            str(item.get("text", ""))
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ) or json.dumps(result, ensure_ascii=False)
        if len(text) > _MAX_TOOL_RESULT_CHARS:
            return text[:_MAX_TOOL_RESULT_CHARS] + "\n[Market data truncated.]"
        return text

    def close(self) -> None:
        self._stop_process()


class CryptoMCPBridge:
    """Load configured analysis servers and dispatch only allowlisted read tools."""

    def __init__(
        self,
        config_path: str | Path,
        *,
        client_factory: Any = MCPStdioClient,
    ) -> None:
        self.config_path = validate_not_private(config_path)
        self.client_factory = client_factory
        self._clients: dict[str, MCPStdioClient] = {}
        self._lock = threading.Lock()
        self._server_configs = self._load_config()
        atexit.register(self.close)

    def _load_config(self) -> dict[str, dict[str, Any]]:
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        servers = raw.get("servers")
        if not isinstance(servers, dict):
            raise ValueError("MCP config must contain a servers object.")
        return servers

    def reload_config(self) -> None:
        """Refresh server allowlists after the MCP manager edits its config."""
        updated = self._load_config()
        with self._lock:
            stale_names = {
                name
                for name, old_config in self._server_configs.items()
                if updated.get(name) != old_config
            }
            stale_clients = [
                self._clients.pop(name)
                for name in stale_names
                if name in self._clients
            ]
            self._server_configs = updated
        for client in stale_clients:
            client.close()

    def names(self) -> set[str]:
        return {
            name
            for name, binding in _BINDINGS.items()
            if self._binding_enabled(binding)
        }

    def _binding_enabled(self, binding: dict[str, Any]) -> bool:
        if binding.get("server") == "native":
            return True
        config = self._server_configs.get(binding["server"])
        allowed = config.get("allowed_tools") if isinstance(config, dict) else None
        return (
            isinstance(config, dict)
            and config.get("enabled") is True
            and isinstance(allowed, list)
            and binding["tool"] in allowed
        )

    def has_tool(self, name: str) -> bool:
        binding = _BINDINGS.get(name)
        return bool(binding and self._binding_enabled(binding))

    def get_tool_declarations(self) -> list[dict]:
        return [
            {
                "name": name,
                "description": (
                    f"{binding['description']} "
                    + (
                        "Screen content is processed locally and is not submitted "
                        "as a market order."
                        if binding.get("native_kind") == "chart_screenshot"
                        else "Read-only market data; not a trading recommendation or order."
                    )
                ),
                "parameters": {
                    "type": "OBJECT",
                    "properties": dict(binding["properties"]),
                    "required": binding.get(
                        "required_properties", list(binding["properties"])
                    ),
                },
            }
            for name, binding in _BINDINGS.items()
            if self._binding_enabled(binding)
        ]

    @staticmethod
    def _validate_arguments(binding: dict[str, Any], args: dict) -> dict:
        properties = binding["properties"]
        allowed = set(properties)
        required = set(binding.get("required_properties", allowed))
        if not required <= set(args) or not set(args) <= allowed:
            raise ValueError(
                f"Expected required arguments {', '.join(sorted(required))}; "
                f"allowed arguments are {', '.join(sorted(allowed))}."
            )
        if "symbol" in args:
            symbol = args["symbol"]
            pattern = (
                r"[A-Za-z0-9]{2,20}(?:/[A-Za-z0-9]{2,20}(?::[A-Za-z0-9]{2,20})?)?"
                if binding.get("server") == "native"
                else r"[A-Za-z0-9]{2,20}"
            )
            if (
                not isinstance(symbol, str)
                or not re.fullmatch(pattern, symbol.strip())
            ):
                raise ValueError("symbol must be a valid market ticker or CCXT pair.")
            validated = {"symbol": symbol.strip().upper()}
            if "profit_target_usd" in args:
                target = args["profit_target_usd"]
                if (
                    isinstance(target, bool)
                    or not isinstance(target, (int, float))
                    or not math.isfinite(target)
                    or target <= 0
                ):
                    raise ValueError("profit_target_usd must be a positive finite number.")
                validated["profit_target_usd"] = float(target)
            if "timeframe" in args:
                timeframe = args["timeframe"]
                if not isinstance(timeframe, str) or timeframe not in {
                    "1m", "3m", "5m", "15m", "30m", "1h", "2h",
                    "4h", "6h", "8h", "12h", "1d", "3d", "1w",
                }:
                    raise ValueError("timeframe must be a supported CCXT timeframe.")
                validated["timeframe"] = timeframe
            if "limit" in args:
                limit = args["limit"]
                if isinstance(limit, bool) or not isinstance(limit, int) or not 52 <= limit <= 1000:
                    raise ValueError("limit must be an integer between 52 and 1000.")
                validated["limit"] = limit
            if "swing_window" in args:
                window = args["swing_window"]
                if isinstance(window, bool) or not isinstance(window, int) or not 1 <= window <= 10:
                    raise ValueError("swing_window must be an integer between 1 and 10.")
                validated["swing_window"] = window
            if "equal_tolerance_pct" in args:
                tolerance = args["equal_tolerance_pct"]
                if (
                    isinstance(tolerance, bool)
                    or not isinstance(tolerance, (int, float))
                    or not math.isfinite(tolerance)
                    or not 0 <= tolerance <= 0.02
                ):
                    raise ValueError("equal_tolerance_pct must be between 0 and 0.02.")
                validated["equal_tolerance_pct"] = float(tolerance)
            return validated
        if not properties:
            if args:
                raise ValueError("This tool does not accept arguments.")
            return {}
        tickers = args.get("tickers")
        ticker_pattern = (
            r"[A-Za-z0-9]{1,15}(?:/[A-Za-z0-9]{1,15}(?::[A-Za-z0-9]{1,15})?)?"
            if binding.get("server") == "native"
            else r"[A-Za-z0-9]{1,15}"
        )
        if (
            not isinstance(tickers, list)
            or not tickers
            or len(tickers) > 10
            or any(
                not isinstance(ticker, str)
                or not re.fullmatch(ticker_pattern, ticker.strip())
                for ticker in tickers
            )
        ):
            raise ValueError("tickers must contain 1-10 valid ticker symbols.")
        return {"tickers": [ticker.strip().upper() for ticker in tickers]}

    @staticmethod
    def _ccxt_symbol(value: str) -> str:
        normalized = value.strip().upper()
        if "/" in normalized:
            return normalized
        for quote in ("USDT", "USDC", "BUSD", "USD", "BTC", "ETH", "EUR"):
            if normalized.endswith(quote) and len(normalized) > len(quote):
                # The default public exchange is Binance spot, where the
                # conventional USD shorthand maps to its USDT market.
                market_quote = "USDT" if quote == "USD" else quote
                return f"{normalized[:-len(quote)]}/{market_quote}"
        return f"{normalized}/USDT"

    @staticmethod
    def _timeframe_minutes(value: str) -> int | None:
        match = re.fullmatch(r"(\d+)(m|h|d)", value.strip().lower())
        if not match:
            return None
        return int(match.group(1)) * {
            "m": 1,
            "h": 60,
            "d": 1440,
        }[match.group(2)]

    def _call_native(self, binding: dict[str, Any], arguments: dict) -> str:
        kind = binding["native_kind"]
        if kind == "chart_screenshot":
            from actions.screen_processor import _capture_screen
            from core.vision_analyzer import analyze_chart_image

            image_bytes, _mime_type = _capture_screen()
            report = analyze_chart_image(image_bytes)
            return json.dumps(report, ensure_ascii=False, allow_nan=False)

        from core.market_data_client import MarketDataClient
        from core.trading_analytics import calculate_indicators

        client = MarketDataClient()
        try:
            if kind == "candles":
                symbol = self._ccxt_symbol(arguments["symbol"])
                timeframe = binding["timeframe"]
                candles = client.fetch_ohlcv(
                    symbol,
                    timeframe=timeframe,
                    limit=200,
                )
                return json.dumps({
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "candles": candles,
                }, ensure_ascii=False, allow_nan=False)

            if kind == "indicators":
                reports = {}
                for ticker in arguments["tickers"]:
                    symbol = self._ccxt_symbol(ticker)
                    timeframes = {}
                    for timeframe in ("15m", "1h"):
                        candles = client.fetch_ohlcv(
                            symbol,
                            timeframe=timeframe,
                            limit=200,
                        )
                        frame = calculate_indicators(candles)
                        latest = frame.iloc[-1]
                        fields = (
                            "close", "ema_20", "ema_50", "rsi_14",
                            "macd", "macd_signal", "macd_histogram", "atr_14",
                            "bollinger_lower", "bollinger_mid", "bollinger_upper",
                        )
                        timeframes[timeframe] = {
                            name: (
                                float(latest[name])
                                if name in frame.columns
                                and latest[name] is not None
                                and math.isfinite(float(latest[name]))
                                else None
                            )
                            for name in fields
                        }
                    reports[symbol] = {"timeframes": timeframes}
                return json.dumps({
                    "source": "JARVIS native CCXT + pandas-ta-classic",
                    "indicators": reports,
                }, ensure_ascii=False, allow_nan=False)

            if kind == "scalp_setup":
                from core.trading_advisor import build_scalp_trade_evaluation

                symbol = self._ccxt_symbol(arguments["symbol"])
                candles_4h = client.fetch_ohlcv(
                    symbol,
                    timeframe="4h",
                    limit=200,
                )
                candles_1h = client.fetch_ohlcv(
                    symbol,
                    timeframe="1h",
                    limit=200,
                )
                candles_1m = client.fetch_ohlcv(
                    symbol,
                    timeframe="1m",
                    limit=200,
                )
                candles_15m = client.fetch_ohlcv(
                    symbol,
                    timeframe="15m",
                    limit=200,
                )
                report = build_scalp_trade_evaluation(
                    symbol=symbol,
                    ohlcv_1m=candles_1m,
                    ohlcv_15m=candles_15m,
                    ohlcv_1h=candles_1h,
                    ohlcv_4h=candles_4h,
                    profit_target_usd=arguments.get("profit_target_usd"),
                )
                return json.dumps(
                    report,
                    ensure_ascii=False,
                    allow_nan=False,
                )

            if kind == "trade_advisory":
                from core.trading_advisor import build_trade_advisory

                symbol = self._ccxt_symbol(arguments["symbol"])
                candles = {
                    timeframe: client.fetch_ohlcv(
                        symbol,
                        timeframe=timeframe,
                        limit=200,
                    )
                    for timeframe in ("4h", "1h", "15m")
                }
                order_book = client.fetch_order_book(symbol, limit=100)
                report = build_trade_advisory(
                    symbol=symbol,
                    ohlcv_1h=candles["1h"],
                    ohlcv_4h=candles["4h"],
                    ohlcv_15m=candles["15m"],
                    order_book=order_book,
                )
                return json.dumps(report, ensure_ascii=False, allow_nan=False)

            if kind == "smc_analysis":
                from core.smc_engine import analyze_smc, fetch_smc_market_data

                symbol = self._ccxt_symbol(arguments["symbol"])
                timeframe = arguments.get("timeframe", "15m")
                market_data = fetch_smc_market_data(
                    client,
                    symbol=symbol,
                    timeframe=timeframe,
                    limit=arguments.get("limit", 200),
                )
                higher_timeframe_ohlcv = {}
                volatility_ohlcv_15m = None
                timeframe_minutes = self._timeframe_minutes(timeframe)
                if timeframe_minutes is not None and timeframe_minutes <= 15:
                    higher_timeframe_ohlcv = {
                        higher_timeframe: client.fetch_ohlcv(
                            symbol,
                            timeframe=higher_timeframe,
                            limit=200,
                        )
                        for higher_timeframe in ("1h", "4h")
                    }
                    if timeframe_minutes < 15:
                        volatility_ohlcv_15m = client.fetch_ohlcv(
                            symbol,
                            timeframe="15m",
                            limit=200,
                        )
                report = analyze_smc(
                    market_data["candles"],
                    symbol=symbol,
                    timeframe=timeframe,
                    swing_window=arguments.get("swing_window", 3),
                    equal_tolerance_pct=arguments.get("equal_tolerance_pct", 0.001),
                    order_book=market_data["order_book"],
                    higher_timeframe_ohlcv=higher_timeframe_ohlcv,
                    volatility_ohlcv_15m=volatility_ohlcv_15m,
                )
                report["market_data_sources"] = market_data["sources"]
                return json.dumps(report, ensure_ascii=False, allow_nan=False)

            raise MCPProtocolError(f"Unknown native crypto operation: {kind}.")
        finally:
            client.close()

    def _client(self, server_name: str) -> MCPStdioClient:
        with self._lock:
            client = self._clients.get(server_name)
            if client is not None:
                return client
            config = self._server_configs[server_name]
            if config.get("transport") != "stdio":
                raise ValueError(f"{server_name} must use stdio transport.")
            command = config.get("command")
            args = config.get("args")
            if (
                not isinstance(command, str)
                or not command
                or not isinstance(args, list)
                or any(not isinstance(arg, str) for arg in args)
            ):
                raise ValueError(f"Invalid command configuration for {server_name}.")
            command_parts = [
                part.replace(
                    "${EXTERNAL_WORKSPACE_ROOT}",
                    str(EXTERNAL_WORKSPACE_ROOT),
                )
                for part in [command, *args]
            ]
            cwd = config.get("cwd")
            if isinstance(cwd, str):
                cwd = cwd.replace(
                    "${EXTERNAL_WORKSPACE_ROOT}",
                    str(EXTERNAL_WORKSPACE_ROOT),
                )
            client = self.client_factory(command_parts, cwd=cwd)
            self._clients[server_name] = client
            return client

    def call(self, name: str, arguments: dict) -> str:
        binding = _BINDINGS.get(name)
        if binding is None or not self._binding_enabled(binding):
            raise ValueError(f"Crypto MCP tool '{name}' is not enabled.")
        if not isinstance(arguments, dict):
            raise ValueError("MCP tool arguments must be an object.")
        safe_arguments = self._validate_arguments(binding, arguments)
        if binding.get("server") == "native":
            return self._call_native(binding, safe_arguments)
        config = self._server_configs[binding["server"]]
        if binding["tool"] not in config.get("allowed_tools", []):
            raise ValueError("Requested MCP tool is not in the read-only allowlist.")
        return self._client(binding["server"]).call_tool(
            binding["tool"], safe_arguments
        )

    def close(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for client in clients:
            client.close()

    def diagnostics(self) -> dict[str, dict[str, Any]]:
        """Expose current child exit codes and captured stderr for diagnostics."""
        with self._lock:
            clients = dict(self._clients)
        return {
            server: client.diagnostics()
            for server, client in clients.items()
        }
