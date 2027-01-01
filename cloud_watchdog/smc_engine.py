"""Public-exchange candle retrieval and deterministic BTCUSD SMC evaluation."""

from __future__ import annotations

import os
import random
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from math import isfinite
from typing import Any

import requests

MIN_CONFLUENCE_SCORE = 3
CANDLE_LIMIT = 200
_REQUEST_TIMEOUT = 12
_RETRIES_PER_EXCHANGE = 2
_MAX_BACKOFF_SECONDS = 8.0
_SWING_LOOKBACK = 20
_POI_LOOKBACK = 30
_RECENT_LOOKBACK = 8


@dataclass(frozen=True)
class Candle:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    @classmethod
    def from_values(
        cls,
        timestamp: Any,
        open_price: Any,
        high: Any,
        low: Any,
        close: Any,
        volume: Any = 0,
    ) -> Candle:
        if isinstance(timestamp, datetime):
            candle_time = timestamp
            if candle_time.tzinfo is None:
                candle_time = candle_time.replace(tzinfo=UTC)
        else:
            numeric_timestamp = float(timestamp)
            if numeric_timestamp > 10_000_000_000:
                numeric_timestamp /= 1000
            candle_time = datetime.fromtimestamp(numeric_timestamp, tz=UTC)
        values = [float(open_price), float(high), float(low), float(close), float(volume)]
        if not all(isfinite(value) for value in values):
            raise ValueError("Candle values must be finite numbers.")
        if values[4] < 0:
            raise ValueError("Candle volume must be non-negative.")
        if values[1] < max(values[0], values[2], values[3]):
            raise ValueError("Candle high must be >= open, low, and close.")
        if values[2] > min(values[0], values[1], values[3]):
            raise ValueError("Candle low must be <= open, high, and close.")
        return cls(candle_time, *values)


@dataclass(frozen=True)
class TradeSetup:
    direction: str
    score: int
    matched_factors: tuple[str, ...]
    entry_zone: tuple[float, float]
    stop_loss: float
    take_profit: float
    risk_reward: float
    timestamp: datetime

    @property
    def actionable(self) -> bool:
        return self.score >= MIN_CONFLUENCE_SCORE


@dataclass(frozen=True)
class Exchange:
    name: str
    base_url: str
    kind: str


EXCHANGES = (
    Exchange("binance", "https://api.binance.com", "binance"),
    Exchange("kraken", "https://api.kraken.com", "kraken"),
    Exchange("coinbase", "https://api.exchange.coinbase.com", "coinbase"),
)


class MarketDataError(RuntimeError):
    """Raised when no configured public exchange can supply both candle sets."""


class SMCEngine:
    """Fetch BTCUSD-compatible candles, then return only threshold-qualified setups."""

    def __init__(
        self,
        *,
        session=None,
        exchanges: tuple[Exchange, ...] = EXCHANGES,
        sleep=time.sleep,
        min_confluence_score: int | None = None,
    ) -> None:
        self.session = session or requests.Session()
        self.exchanges = exchanges
        self.sleep = sleep
        if min_confluence_score is None:
            try:
                min_confluence_score = int(
                    os.environ.get("MIN_CONFLUENCE_SCORE", MIN_CONFLUENCE_SCORE)
                )
            except (TypeError, ValueError) as exc:
                raise ValueError("MIN_CONFLUENCE_SCORE must be an integer from 1 to 4.") from exc
        if (
            isinstance(min_confluence_score, bool)
            or not isinstance(min_confluence_score, int)
            or not 1 <= min_confluence_score <= 4
        ):
            raise ValueError("MIN_CONFLUENCE_SCORE must be an integer from 1 to 4.")
        self.min_confluence_score = min_confluence_score

    def fetch_candles(self) -> tuple[list[Candle], list[Candle], str]:
        """Fetch both frames from an exchange; retry and fail over on errors."""
        errors: list[str] = []
        for exchange in self.exchanges:
            for attempt in range(_RETRIES_PER_EXCHANGE):
                try:
                    hourly = self._fetch_exchange(exchange, "1h")
                    fifteen = self._fetch_exchange(exchange, "15m")
                    if len(hourly) < 30 or len(fifteen) < 30:
                        raise MarketDataError(
                            f"{exchange.name} returned too few candles "
                            f"(1h={len(hourly)}, 15m={len(fifteen)})."
                        )
                    return hourly, fifteen, exchange.name
                except (
                    requests.RequestException,
                    ValueError,
                    TypeError,
                    KeyError,
                    IndexError,
                    MarketDataError,
                ) as exc:
                    errors.append(f"{exchange.name} attempt {attempt + 1}: {exc}")
                    if attempt + 1 < _RETRIES_PER_EXCHANGE:
                        self.sleep(min(2**attempt + random.uniform(0, 0.2), _MAX_BACKOFF_SECONDS))
        details = "; ".join(errors[-6:])
        raise MarketDataError(f"All public candle sources failed: {details}")

    def analyze(self) -> TradeSetup | None:
        hourly, fifteen, _exchange_name = self.fetch_candles()
        return evaluate_smc_setup(
            hourly,
            fifteen,
            min_confluence_score=self.min_confluence_score,
        )

    def _fetch_exchange(self, exchange: Exchange, timeframe: str) -> list[Candle]:
        if exchange.kind == "binance":
            return self._fetch_binance(exchange, timeframe)
        if exchange.kind == "kraken":
            return self._fetch_kraken(exchange, timeframe)
        if exchange.kind == "coinbase":
            return self._fetch_coinbase(exchange, timeframe)
        raise ValueError(f"Unsupported exchange kind {exchange.kind!r}.")

    def _fetch_binance(self, exchange: Exchange, timeframe: str) -> list[Candle]:
        params = {
            "symbol": "BTCUSDT",
            "interval": "1h" if timeframe == "1h" else "15m",
            "limit": CANDLE_LIMIT,
        }
        response = self.session.get(
            f"{exchange.base_url}/api/v3/klines",
            params=params,
            timeout=_REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list):
            raise TypeError("Binance klines response must be an array.")
        return [
            Candle.from_values(row[0], row[1], row[2], row[3], row[4], row[5])
            for row in rows
            if isinstance(row, (list, tuple)) and len(row) >= 6
        ]

    def _fetch_kraken(self, exchange: Exchange, timeframe: str) -> list[Candle]:
        params = {"pair": "XBTUSD", "interval": 60 if timeframe == "1h" else 15}
        response = self.session.get(
            f"{exchange.base_url}/0/public/OHLC",
            params=params,
            timeout=_REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict) or body.get("error"):
            raise ValueError(f"Kraken OHLC error: {body.get('error') if isinstance(body, dict) else body}")
        result = body.get("result")
        if not isinstance(result, dict):
            raise TypeError("Kraken OHLC response has no result object.")
        rows = next((value for key, value in result.items() if key != "last"), None)
        if not isinstance(rows, list):
            raise TypeError("Kraken OHLC response contains no candle array.")
        # Kraken's final candle is still forming; omit it.
        return [
            Candle.from_values(row[0], row[1], row[2], row[3], row[4], row[6])
            for row in rows[:-1]
            if isinstance(row, (list, tuple)) and len(row) >= 7
        ]

    def _fetch_coinbase(self, exchange: Exchange, timeframe: str) -> list[Candle]:
        granularity = 3600 if timeframe == "1h" else 900
        response = self.session.get(
            f"{exchange.base_url}/products/BTC-USD/candles",
            params={"granularity": granularity},
            timeout=_REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        rows = response.json()
        if not isinstance(rows, list):
            raise TypeError("Coinbase candles response must be an array.")
        candles = [
            Candle.from_values(row[0], row[3], row[2], row[1], row[4], row[5])
            for row in rows
            if isinstance(row, (list, tuple)) and len(row) >= 6
        ]
        return sorted(candles, key=lambda candle: candle.timestamp)


def evaluate_smc_setup(
    hourly: list[Candle],
    fifteen_minute: list[Candle],
    *,
    min_confluence_score: int = MIN_CONFLUENCE_SCORE,
) -> TradeSetup | None:
    """Score the four requested SMC factors and filter below-threshold setups."""
    if not 1 <= min_confluence_score <= 4:
        raise ValueError("min_confluence_score must be from 1 to 4.")
    if len(hourly) < 30 or len(fifteen_minute) < 30:
        return None

    hour = sorted(hourly, key=lambda candle: candle.timestamp)
    fifteen = sorted(fifteen_minute, key=lambda candle: candle.timestamp)
    candidates = []
    for direction in ("LONG", "SHORT"):
        matched: list[str] = []
        structure = _hourly_structure(hour, direction)
        if structure:
            matched.append("1H trend bias aligned with discount/premium zone")
        poi = _find_hourly_poi(hour, direction)
        if poi:
            matched.append("Unmitigated 1H order block or fair value gap")
        sweep = _find_liquidity_sweep(fifteen, direction)
        if sweep:
            matched.append("Recent buy-side or sell-side liquidity sweep")
        execution_fvg = _find_execution_fvg(fifteen, direction)
        mss = _has_market_structure_shift(fifteen, direction, sweep)
        if execution_fvg and mss:
            matched.append("15m market structure shift with fair value gap")
        score = len(matched)
        if score < min_confluence_score:
            continue
        setup = _make_setup(
            direction,
            score,
            tuple(matched),
            hour,
            fifteen,
            poi,
            execution_fvg,
        )
        if setup is not None:
            candidates.append(setup)
    if not candidates:
        return None
    return max(candidates, key=lambda candidate: (candidate.score, candidate.timestamp))


def _hourly_structure(candles: list[Candle], direction: str) -> bool:
    window = candles[-_SWING_LOOKBACK:]
    midpoint = (max(item.high for item in window) + min(item.low for item in window)) / 2
    first_close = window[0].close
    last_close = window[-1].close
    if direction == "LONG":
        return last_close > first_close and last_close <= midpoint
    return last_close < first_close and last_close >= midpoint


def _find_hourly_poi(
    candles: list[Candle],
    direction: str,
) -> tuple[float, float] | None:
    start = max(0, len(candles) - _POI_LOOKBACK - 2)
    for index in range(len(candles) - 3, start - 1, -1):
        first, _middle, third = candles[index : index + 3]
        if direction == "LONG" and first.high < third.low:
            zone = (first.high, third.low)
            if all(item.low > zone[0] for item in candles[index + 3 :]):
                return zone
        if direction == "SHORT" and first.low > third.high:
            zone = (third.high, first.low)
            if all(item.high < zone[1] for item in candles[index + 3 :]):
                return zone
        # A basic order-block fallback: the candle immediately preceding a strong
        # directional displacement is retained only while the zone is unmitigated.
        if index + 1 < len(candles):
            impulse = candles[index + 1]
            prior = candles[index]
            if direction == "LONG" and prior.close < prior.open and impulse.close > prior.high:
                zone = (prior.low, prior.open)
                if all(item.low > zone[0] for item in candles[index + 2 :]):
                    return zone
            if direction == "SHORT" and prior.close > prior.open and impulse.close < prior.low:
                zone = (prior.open, prior.high)
                if all(item.high < zone[1] for item in candles[index + 2 :]):
                    return zone
    return None


def _find_liquidity_sweep(
    candles: list[Candle],
    direction: str,
) -> tuple[int, float] | None:
    start = max(5, len(candles) - _RECENT_LOOKBACK)
    for index in range(len(candles) - 1, start - 1, -1):
        prior = candles[max(0, index - 12) : index]
        if len(prior) < 4:
            continue
        if direction == "LONG":
            swing_low = min(item.low for item in prior)
            if candles[index].low < swing_low and candles[index].close > swing_low:
                return index, swing_low
        else:
            swing_high = max(item.high for item in prior)
            if candles[index].high > swing_high and candles[index].close < swing_high:
                return index, swing_high
    return None


def _find_execution_fvg(
    candles: list[Candle],
    direction: str,
) -> tuple[int, float, float] | None:
    start = max(0, len(candles) - _RECENT_LOOKBACK - 2)
    for index in range(len(candles) - 1, start + 1, -1):
        first, third = candles[index - 2], candles[index]
        if direction == "LONG" and first.high < third.low:
            zone = (first.high, third.low)
            if all(item.low > zone[0] for item in candles[index + 1 :]):
                return index, zone[0], zone[1]
        if direction == "SHORT" and first.low > third.high:
            zone = (third.high, first.low)
            if all(item.high < zone[1] for item in candles[index + 1 :]):
                return index, zone[0], zone[1]
    return None


def _has_market_structure_shift(
    candles: list[Candle],
    direction: str,
    sweep: tuple[int, float] | None,
) -> bool:
    if sweep is None:
        return False
    sweep_index, _level = sweep
    after_sweep = candles[sweep_index + 1 :]
    if not after_sweep:
        return False
    before = candles[max(0, sweep_index - 12) : sweep_index]
    if len(before) < 3:
        return False
    if direction == "LONG":
        return max(item.close for item in after_sweep) > max(item.high for item in before)
    return min(item.close for item in after_sweep) < min(item.low for item in before)


def _make_setup(
    direction: str,
    score: int,
    matched: tuple[str, ...],
    hourly: list[Candle],
    fifteen: list[Candle],
    poi: tuple[float, float] | None,
    fvg: tuple[int, float, float] | None,
) -> TradeSetup | None:
    reference_zone = poi or ((fvg[1], fvg[2]) if fvg else None)
    if reference_zone is None:
        return None
    entry_low, entry_high = sorted(reference_zone)
    recent = fifteen[-_RECENT_LOOKBACK:]
    if direction == "LONG":
        structural_stop = min((item.low for item in recent), default=entry_low)
        stop = min(structural_stop, entry_low)
        risk = entry_high - stop
        if risk <= 0:
            return None
        target = entry_high + 2 * risk
    else:
        structural_stop = max((item.high for item in recent), default=entry_high)
        stop = max(structural_stop, entry_high)
        risk = stop - entry_low
        if risk <= 0:
            return None
        target = entry_low - 2 * risk
    reward = abs(target - (entry_low + entry_high) / 2)
    risk_reward = reward / risk
    return TradeSetup(
        direction=direction,
        score=score,
        matched_factors=matched,
        entry_zone=(round(entry_low, 2), round(entry_high, 2)),
        stop_loss=round(stop, 2),
        take_profit=round(target, 2),
        risk_reward=round(risk_reward, 2),
        timestamp=fifteen[-1].timestamp,
    )


__all__ = [
    "EXCHANGES",
    "MIN_CONFLUENCE_SCORE",
    "Candle",
    "MarketDataError",
    "SMCEngine",
    "TradeSetup",
    "evaluate_smc_setup",
]
