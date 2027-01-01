"""Read-only public market data access through CCXT."""

from __future__ import annotations

import copy
import re
import threading
import time
from typing import Any


_EXCHANGES = {
    "binance": ("binance", "spot"),
    "kraken": ("kraken", "spot"),
    "binanceusdm": ("binanceusdm", "perpetual"),
}
_TIMEFRAMES = {
    "1m", "3m", "5m", "15m", "30m",
    "1h", "2h", "4h", "6h", "8h", "12h",
    "1d", "3d", "1w", "1M",
}
_SYMBOL = re.compile(r"^[A-Z0-9]{2,20}/[A-Z0-9]{2,20}(?::[A-Z0-9]{2,20})?$")
_REQUEST_TIMEOUT_MS = 10_000
_STALE_CACHE_TTL_SECONDS = 300


class _ExchangeRequestFailure(RuntimeError):
    def __init__(self, error: Exception, attempts: int) -> None:
        super().__init__(str(error))
        self.error = error
        self.attempts = attempts


class MarketDataError(RuntimeError):
    """Raised when public exchange data cannot be retrieved or validated."""


def _validate_symbol(symbol: str) -> str:
    if not isinstance(symbol, str):
        raise ValueError("symbol must be a CCXT market symbol such as BTC/USDT.")
    normalized = symbol.strip().upper()
    if not _SYMBOL.fullmatch(normalized):
        raise ValueError("symbol must be a valid CCXT market symbol.")
    return normalized


class MarketDataClient:
    """Read-only CCXT client for public candles, order books, and tickers.

    Only explicitly supported public exchange classes are constructed. No API
    credentials are accepted or attached, and the wrapper exposes no order or
    account methods.
    """

    def __init__(
        self,
        exchange_id: str = "binance",
        *,
        exchange: Any = None,
        fallback_exchange_id: str = "kraken",
        fallback_exchange: Any = None,
        retry_attempts: int = 3,
        backoff_base: float = 0.5,
        sleep: Any = time.sleep,
    ) -> None:
        if not isinstance(exchange_id, str) or exchange_id not in _EXCHANGES:
            raise ValueError(
                f"exchange_id must be one of: {', '.join(_EXCHANGES)}."
            )
        if (
            not isinstance(fallback_exchange_id, str)
            or fallback_exchange_id not in _EXCHANGES
            or fallback_exchange_id == exchange_id
        ):
            raise ValueError("fallback_exchange_id must be a different supported exchange.")
        if isinstance(retry_attempts, bool) or not isinstance(retry_attempts, int) or retry_attempts < 0:
            raise ValueError("retry_attempts must be a non-negative integer.")
        if (
            isinstance(backoff_base, bool)
            or not isinstance(backoff_base, (int, float))
            or backoff_base < 0
        ):
            raise ValueError("backoff_base must be a non-negative number.")
        if not callable(sleep):
            raise ValueError("sleep must be callable.")
        self.exchange_id = exchange_id
        self._primary_exchange_id = exchange_id
        self._fallback_exchange_id = fallback_exchange_id
        self._retry_attempts = retry_attempts
        self._backoff_base = float(backoff_base)
        self._sleep = sleep
        self._request_lock = threading.RLock()
        self._injected_exchange = exchange is not None
        self._fallback_exchange = fallback_exchange
        self._response_cache: dict[tuple[Any, ...], tuple[float, Any, str]] = {}
        self.last_fetch_metadata: dict[str, Any] = {}
        self.market_type = _EXCHANGES[exchange_id][1]
        if exchange is not None:
            self._exchange = exchange
            return
        self._ccxt = None
        self._timeout_ms = _REQUEST_TIMEOUT_MS
        self._exchange = self._create_exchange(exchange_id)

    def _create_exchange(self, exchange_id: str) -> Any:
        ccxt = getattr(self, "_ccxt", None)
        if ccxt is None:
            try:
                import ccxt as ccxt_module
            except ImportError as exc:
                raise MarketDataError(
                    "CCXT is not installed; install the quantitative-analysis dependencies."
                ) from exc
            ccxt = ccxt_module
            self._ccxt = ccxt
        try:
            exchange_class_name = _EXCHANGES[exchange_id][0]
            exchange_class = getattr(ccxt, exchange_class_name, None)
        except AttributeError:
            exchange_class = None
        if exchange_class is None:
            raise MarketDataError(
                f"Installed CCXT does not provide '{exchange_class_name}'."
            )
        return exchange_class({
            "timeout": getattr(self, "_timeout_ms", 30_000),
            "enableRateLimit": True,
            "options": {
                "defaultType": "future" if _EXCHANGES[exchange_id][1] == "perpetual" else "spot",
                "adjustForTimeDifference": True,
            },
        })

    def _retry_request(self, exchange: Any, method_name: str, *args: Any, **kwargs: Any) -> Any:
        last_error = None
        for attempt in range(self._retry_attempts + 1):
            try:
                return getattr(exchange, method_name)(*args, **kwargs)
            except Exception as exc:
                last_error = exc
                if "timeout" in type(exc).__name__.casefold():
                    break
                if attempt < self._retry_attempts:
                    self._sleep(self._backoff_base * (2 ** attempt))
        assert last_error is not None
        raise _ExchangeRequestFailure(last_error, attempt + 1) from last_error

    @staticmethod
    def _request_error_name(error: Exception) -> str:
        return type(error).__name__

    def _cached_response(self, key: tuple[Any, ...]) -> Any | None:
        entry = self._response_cache.get(key)
        if entry is None:
            return None
        cached_at, value, exchange_id = entry
        age_seconds = max(0.0, time.monotonic() - cached_at)
        if age_seconds > _STALE_CACHE_TTL_SECONDS:
            return None
        self.last_fetch_metadata = {
            "exchange": exchange_id,
            "source": "recent_cache",
            "stale": True,
            "age_seconds": round(age_seconds, 3),
        }
        return copy.deepcopy(value)

    def _cache_response(self, key: tuple[Any, ...], value: Any) -> None:
        self._response_cache[key] = (
            time.monotonic(),
            copy.deepcopy(value),
            self.exchange_id,
        )
        self.last_fetch_metadata = {
            "exchange": self.exchange_id,
            "source": "live",
            "stale": False,
            "age_seconds": 0.0,
        }

    def _get_fallback_exchange(self) -> Any | None:
        if self._fallback_exchange is not None:
            return self._fallback_exchange
        if self._injected_exchange:
            return None
        self._fallback_exchange = self._create_exchange(self._fallback_exchange_id)
        return self._fallback_exchange

    def _fetch_with_retry(self, method_name: str, *args: Any, **kwargs: Any) -> Any:
        with self._request_lock:
            primary_id = self.exchange_id
            try:
                return self._retry_request(
                    self._exchange,
                    method_name,
                    *args,
                    **kwargs,
                )
            except Exception as primary_failure:
                primary_error = (
                    primary_failure.error
                    if isinstance(primary_failure, _ExchangeRequestFailure)
                    else primary_failure
                )
                primary_attempts = (
                    primary_failure.attempts
                    if isinstance(primary_failure, _ExchangeRequestFailure)
                    else 1
                )
                try:
                    fallback = self._get_fallback_exchange()
                except Exception as fallback_init_error:
                    raise MarketDataError(
                        f"{primary_id} {method_name} request failed after "
                        f"{primary_attempts} attempts ({self._request_error_name(primary_error)}); "
                        f"fallback initialization failed ({type(fallback_init_error).__name__})."
                    ) from fallback_init_error
                if fallback is None:
                    raise MarketDataError(
                        f"{primary_id} {method_name} request failed after "
                        f"{primary_attempts} attempts ({self._request_error_name(primary_error)}); "
                        "no fallback exchange is configured."
                    ) from primary_error
                try:
                    result = self._retry_request(
                        fallback,
                        method_name,
                        *args,
                        **kwargs,
                    )
                except Exception as fallback_failure:
                    fallback_error = (
                        fallback_failure.error
                        if isinstance(fallback_failure, _ExchangeRequestFailure)
                        else fallback_failure
                    )
                    fallback_attempts = (
                        fallback_failure.attempts
                        if isinstance(fallback_failure, _ExchangeRequestFailure)
                        else 1
                    )
                    raise MarketDataError(
                        f"{primary_id} and {self._fallback_exchange_id} "
                        f"{method_name} requests failed after {primary_attempts} and "
                        f"{fallback_attempts} attempts "
                        f"({self._request_error_name(primary_error)}, "
                        f"{self._request_error_name(fallback_error)})."
                    ) from fallback_error

                previous = self._exchange
                self._exchange = fallback
                self.exchange_id = self._fallback_exchange_id
                self.market_type = _EXCHANGES[self.exchange_id][1]
                if previous is not self._fallback_exchange:
                    close = getattr(previous, "close", None)
                    if callable(close):
                        close()
                return result

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str = "1h",
        limit: int = 200,
        *,
        since: int | None = None,
    ) -> list[list[float]]:
        market_symbol = _validate_symbol(symbol)
        if timeframe not in _TIMEFRAMES:
            raise ValueError(f"timeframe must be one of: {', '.join(sorted(_TIMEFRAMES))}.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer between 1 and 1000.")
        if since is not None and (
            isinstance(since, bool) or not isinstance(since, int) or since < 0
        ):
            raise ValueError("since must be a non-negative UTC millisecond timestamp.")
        try:
            cache_key = ("fetch_ohlcv", market_symbol, timeframe, since, limit)
            try:
                candles = self._fetch_with_retry(
                    "fetch_ohlcv",
                    market_symbol,
                    timeframe=timeframe,
                    since=since,
                    limit=limit,
                )
            except MarketDataError:
                cached = self._cached_response(cache_key)
                if cached is not None:
                    return cached
                raise
        except Exception as exc:
            if isinstance(exc, MarketDataError):
                raise
            raise MarketDataError(
                f"{self.exchange_id} OHLCV request failed: {type(exc).__name__}."
            ) from exc
        if not isinstance(candles, list):
            raise MarketDataError("Exchange returned an invalid OHLCV response.")
        normalized: list[list[float]] = []
        for candle in candles:
            if not isinstance(candle, (list, tuple)) or len(candle) < 6:
                raise MarketDataError("Exchange returned a malformed OHLCV candle.")
            try:
                row = [float(value) for value in candle[:6]]
            except (TypeError, ValueError) as exc:
                raise MarketDataError(
                    "Exchange returned non-numeric OHLCV values."
                ) from exc
            if not all(map(lambda value: value == value and abs(value) != float("inf"), row)):
                raise MarketDataError("Exchange returned non-finite OHLCV values.")
            normalized.append(row)
        self._cache_response(cache_key, normalized)
        return normalized

    def fetch_order_book(
        self,
        symbol: str,
        limit: int = 20,
    ) -> dict[str, Any]:
        market_symbol = _validate_symbol(symbol)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer between 1 and 1000.")
        cache_key = ("fetch_order_book", market_symbol, limit)
        try:
            try:
                book = self._fetch_with_retry(
                    "fetch_order_book",
                    market_symbol,
                    limit=limit,
                )
            except MarketDataError:
                cached = self._cached_response(cache_key)
                if cached is not None:
                    return cached
                raise
        except Exception as exc:
            if isinstance(exc, MarketDataError):
                raise
            raise MarketDataError(
                f"{self.exchange_id} order-book request failed: {type(exc).__name__}."
            ) from exc
        bids, asks = book.get("bids"), book.get("asks")
        if not isinstance(bids, list) or not isinstance(asks, list):
            raise MarketDataError("Exchange returned an invalid order book.")
        best_bid = float(bids[0][0]) if bids else None
        best_ask = float(asks[0][0]) if asks else None
        spread = (
            best_ask - best_bid
            if best_bid is not None and best_ask is not None
            else None
        )
        normalized_book = {
            "exchange": self.exchange_id,
            "symbol": market_symbol,
            "timestamp": book.get("timestamp"),
            "best_bid": best_bid,
            "best_ask": best_ask,
            "spread": spread,
            "spread_percent": (
                spread / ((best_ask + best_bid) / 2) * 100
                if spread is not None and best_ask + best_bid
                else None
            ),
            "bids": bids[:limit],
            "asks": asks[:limit],
        }
        self._cache_response(cache_key, normalized_book)
        return normalized_book

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        market_symbol = _validate_symbol(symbol)
        try:
            ticker = self._exchange.fetch_ticker(market_symbol)
        except Exception as exc:
            raise MarketDataError(
                f"{self.exchange_id} ticker request failed: {type(exc).__name__}."
            ) from exc
        if not isinstance(ticker, dict):
            raise MarketDataError("Exchange returned an invalid ticker response.")
        fields = (
            "symbol", "timestamp", "datetime", "high", "low", "bid", "ask",
            "last", "close", "baseVolume", "quoteVolume", "percentage",
            "average", "vwap",
        )
        return {
            "exchange": self.exchange_id,
            "market_type": self.market_type,
            **{field: ticker.get(field) for field in fields},
        }

    def close(self) -> None:
        """Release CCXT resources if the exchange implementation supports it."""
        exchanges = {id(self._exchange): self._exchange}
        if self._fallback_exchange is not None:
            exchanges[id(self._fallback_exchange)] = self._fallback_exchange
        for exchange in exchanges.values():
            close = getattr(exchange, "close", None)
            if callable(close):
                close()
