"""One-shot diagnostic for the native crypto indicator tool.

Run from the JARVIS root with:
    python scripts/diagnose_crypto_mcp.py BTC ETH

Indicators now use JARVIS's local CCXT + pandas-ta-classic engine and do not
spawn the removed Node analysis package. Results go to stdout; failures include
a traceback and any remaining external-child diagnostics on stderr.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.crypto_mcp import CryptoMCPBridge


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "tickers",
        nargs="*",
        default=["BTC"],
        help="1-10 ticker symbols (default: BTC)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "config" / "mcp_servers.json",
        help="MCP configuration file",
    )
    args = parser.parse_args()

    bridge = None
    try:
        bridge = CryptoMCPBridge(args.config)
        result = bridge.call("get_crypto_indicators", {"tickers": args.tickers})
        print(result)
        return 0
    except Exception as exc:
        traceback.print_exc()
        child_diagnostics = getattr(exc, "diagnostics", None)
        if child_diagnostics is not None:
            print(
                "MCP child diagnostics: "
                + json.dumps(child_diagnostics, ensure_ascii=False),
                file=sys.stderr,
            )
        elif bridge is not None:
            print(
                "MCP child diagnostics: "
                + json.dumps(bridge.diagnostics(), ensure_ascii=False),
                file=sys.stderr,
            )
        return 1
    finally:
        if bridge is not None:
            bridge.close()


if __name__ == "__main__":
    raise SystemExit(main())
