"""Opt-in asynchronous monitor for read-only quantitative crypto alerts.

Run with ``python -m core.watchdog``. This process only reads public market
data and reports qualifying analysis; it never submits or manages orders.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import platform
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any

from core.market_data_client import MarketDataClient
from core.trading_advisor import MIN_CONFLUENCE_SCORE, build_trade_advisory

_LOG = logging.getLogger("jarvis.crypto_watchdog")
_DEFAULT_SYMBOLS = ("BTC/USDT", "ETH/USDT")


def fetch_crypto_candles(
    client: Any,
    symbol: str,
    timeframe: str,
    *,
    limit: int = 200,
) -> list[list[float]]:
    """Fetch validated OHLCV rows through JARVIS's public CCXT client."""
    return client.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)


def calculate_technical_indicators(ohlcv: Any):
    """Run JARVIS's deterministic pandas-ta-classic indicator pipeline."""
    from core.trading_analytics import calculate_indicators

    return calculate_indicators(ohlcv)


def _last_candle_timestamp(candles: Sequence[Sequence[float]]) -> int | float | None:
    if not candles:
        return None
    try:
        stamp = float(candles[-1][0])
    except (TypeError, ValueError, IndexError):
        return None
    return stamp if math.isfinite(stamp) else None


class AlertNotifier:
    """Emit structured cards to logs and optionally beep on Windows."""

    def __init__(self, *, windows_beep: bool = False) -> None:
        self.windows_beep = windows_beep

    def send(self, card: dict[str, Any]) -> None:
        payload = json.dumps(card, ensure_ascii=False, sort_keys=True, allow_nan=False)
        _LOG.warning("CRYPTO_TRADE_ALERT %s", payload)
        if self.windows_beep and platform.system() == "Windows":
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            except (ImportError, RuntimeError, OSError):
                _LOG.exception("Windows alert beep could not be played.")


class CryptoWatchdog:
    """Poll public candles/depth and alert only on eligible >=75% cards.

    The advisor's existing 30/30/40 confluence logic remains the source of
    truth. Poll calls run in worker threads so network I/O never blocks the
    asyncio loop. A qualifying card is emitted at most once per 15m candle and
    direction for each symbol.
    """

    def __init__(
        self,
        *,
        symbols: Sequence[str] = _DEFAULT_SYMBOLS,
        interval_seconds: int = 60,
        market_client: Any | None = None,
        notifier: Any | None = None,
        candle_limit: int = 200,
        order_book_limit: int = 100,
    ) -> None:
        if (
            isinstance(interval_seconds, bool)
            or not isinstance(interval_seconds, int)
            or not 60 <= interval_seconds <= 300
        ):
            raise ValueError("interval_seconds must be an integer from 60 through 300.")
        if not symbols:
            raise ValueError("At least one trading symbol is required.")
        if (
            isinstance(candle_limit, bool)
            or not isinstance(candle_limit, int)
            or not 52 <= candle_limit <= 1000
        ):
            raise ValueError("candle_limit must be an integer from 52 through 1000.")
        if (
            isinstance(order_book_limit, bool)
            or not isinstance(order_book_limit, int)
            or not 1 <= order_book_limit <= 1000
        ):
            raise ValueError("order_book_limit must be an integer from 1 through 1000.")

        normalized_symbols = []
        for symbol in symbols:
            if not isinstance(symbol, str):
                raise ValueError("Every symbol must be a CCXT market symbol.")
            cleaned = symbol.strip().upper()
            if "/" not in cleaned or len(cleaned.split("/")) != 2:
                raise ValueError(f"Invalid CCXT market symbol: {symbol!r}.")
            normalized_symbols.append(cleaned)
        if len(set(normalized_symbols)) != len(normalized_symbols):
            raise ValueError("Trading symbols must be unique.")

        self.symbols = tuple(normalized_symbols)
        self.interval_seconds = interval_seconds
        self.market_client = market_client or MarketDataClient()
        self.notifier = notifier or AlertNotifier()
        self.candle_limit = candle_limit
        self.order_book_limit = order_book_limit
        self._stop_event = asyncio.Event()
        self._last_alerted: dict[tuple[str, str], int | float | None] = {}
        self._closed = False

    def _evaluate_symbol(self, symbol: str) -> dict[str, Any]:
        candles_1h = fetch_crypto_candles(
            self.market_client,
            symbol,
            "1h",
            limit=self.candle_limit,
        )
        candles_4h = fetch_crypto_candles(
            self.market_client,
            symbol,
            "4h",
            limit=self.candle_limit,
        )
        candles_15m = fetch_crypto_candles(
            self.market_client,
            symbol,
            "15m",
            limit=self.candle_limit,
        )
        order_book = self.market_client.fetch_order_book(
            symbol,
            limit=self.order_book_limit,
        )
        indicators = {
            "1h": calculate_technical_indicators(candles_1h),
            "4h": calculate_technical_indicators(candles_4h),
            "15m": calculate_technical_indicators(candles_15m),
        }
        result = build_trade_advisory(
            symbol=symbol,
            ohlcv_1h=candles_1h,
            ohlcv_4h=candles_4h,
            ohlcv_15m=candles_15m,
            order_book=order_book,
            precomputed_indicators=indicators,
        )
        result["_last_15m_candle"] = _last_candle_timestamp(candles_15m)
        return result

    async def poll_once(self) -> list[dict[str, Any]]:
        """Check each symbol once, return cards newly emitted this cycle."""
        emitted: list[dict[str, Any]] = []
        for symbol in self.symbols:
            try:
                result = await asyncio.to_thread(self._evaluate_symbol, symbol)
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOG.exception("Watchdog market check failed for %s.", symbol)
                continue

            score = result.get("confluence_score")
            card = result.get("trade_advisory_card")
            if (
                result.get("status") != "advisory"
                or not isinstance(score, (int, float))
                or isinstance(score, bool)
                or not math.isfinite(score)
                or score < MIN_CONFLUENCE_SCORE
                or not isinstance(card, dict)
            ):
                continue

            direction = card.get("direction")
            candle_time = result.get("_last_15m_candle")
            if direction not in {"long", "short"}:
                _LOG.error(
                    "Suppressing malformed advisory for %s: invalid direction.",
                    symbol,
                )
                continue
            alert_key = (symbol, direction)
            if self._last_alerted.get(alert_key, object()) == candle_time:
                continue

            public_card = {
                **card,
                "status": "high_confidence_setup",
                "confluence_score": float(score),
                "threshold": MIN_CONFLUENCE_SCORE,
                "observed_at": datetime.now(timezone.utc).isoformat(),
            }
            try:
                await asyncio.to_thread(self.notifier.send, public_card)
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOG.exception("Could not emit watchdog alert for %s.", symbol)
                continue
            self._last_alerted[alert_key] = candle_time
            emitted.append(public_card)
        return emitted

    async def run(self) -> None:
        """Poll continuously until cancelled or :meth:`stop` is called."""
        _LOG.info(
            "Crypto watchdog started for %s; polling every %ss (alerts >= %.0f%%).",
            ", ".join(self.symbols),
            self.interval_seconds,
            MIN_CONFLUENCE_SCORE,
        )
        try:
            while not self._stop_event.is_set():
                await self.poll_once()
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=self.interval_seconds,
                    )
                except asyncio.TimeoutError:
                    continue
        finally:
            self.close()

    def stop(self) -> None:
        """Request a graceful stop from the running event loop."""
        self._stop_event.set()

    def close(self) -> None:
        """Close exchange resources exactly once."""
        if not self._closed:
            self._closed = True
            self.market_client.close()


async def _run_from_cli(args: argparse.Namespace) -> None:
    watchdog = CryptoWatchdog(
        symbols=args.symbols,
        interval_seconds=args.interval,
        notifier=AlertNotifier(windows_beep=args.windows_beep),
    )
    try:
        await watchdog.run()
    except KeyboardInterrupt:
        watchdog.stop()
    finally:
        watchdog.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Monitor public crypto market data for quantitative alerts."
    )
    parser.add_argument(
        "symbols",
        nargs="*",
        default=list(_DEFAULT_SYMBOLS),
        help="CCXT market symbols (default: BTC/USDT ETH/USDT)",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=60,
        help="poll interval in seconds, from 60 to 300 (default: 60)",
    )
    parser.add_argument(
        "--windows-beep",
        action="store_true",
        help="play a native Windows alert beep when a new setup is detected",
    )
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    asyncio.run(_run_from_cli(args))


if __name__ == "__main__":
    main()
