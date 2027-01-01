import math

import pytest

from core.market_data_client import MarketDataClient, MarketDataError
from core.trading_analytics import (
    AnalyticsError,
    build_analysis_report,
    build_live_analysis_report,
    calculate_fibonacci_levels,
    calculate_trade_setup,
    calculate_indicators,
    detect_support_resistance,
)


def _candles(count=120, *, trend=0.25):
    candles = []
    price = 100.0
    for index in range(count):
        price += trend + math.sin(index / 4) * 0.3
        candles.append([
            1_700_000_000_000 + index * 3_600_000,
            price - 0.2,
            price + 1.0,
            price - 1.0,
            price,
            10.0 + index / 10,
        ])
    return candles


def test_calculate_indicators_includes_requested_indicator_families():
    result = calculate_indicators(_candles())

    expected = {
        "ema_20", "ema_50", "sma_20", "sma_50", "rsi_14",
        "macd", "macd_signal", "macd_histogram", "atr_14",
        "bollinger_lower", "bollinger_mid", "bollinger_upper",
        "ichimoku_conversion", "ichimoku_base", "ichimoku_span_a",
        "ichimoku_span_b", "williams_r_14",
    }
    assert expected.issubset(result.columns)
    assert result["ema_20"].notna().any()
    assert result["rsi_14"].notna().any()
    assert result["atr_14"].notna().any()


def test_report_builds_bullish_atr_long_plan_from_ccxt_rows():
    report = build_analysis_report(
        _candles(),
        symbol="btc/usdt",
        timeframe="1h",
        risk_reward=2,
        atr_stop_multiple=1.5,
    )

    assert report["symbol"] == "BTC/USDT"
    assert report["momentum_bias"] == "bullish"
    assert report["risk_plan"]["direction"] == "long"
    plan = report["risk_plan"]
    assert plan["stop_loss"] < plan["entry"] < plan["target"]
    assert plan["risk_per_unit"] == pytest.approx(
        report["indicators"]["atr_14"] * 1.5
    )
    assert plan["reward_per_unit"] == pytest.approx(plan["risk_per_unit"] * 2)
    assert "calculated from historical" in report["disclaimer"]


@pytest.mark.parametrize("direction,stop_comparison,target_comparison", [
    ("long", lambda stop, entry: stop < entry, lambda target, entry: target > entry),
    ("short", lambda stop, entry: stop > entry, lambda target, entry: target < entry),
])
def test_explicit_trade_direction_uses_correct_atr_stop_and_target(
    direction, stop_comparison, target_comparison,
):
    report = build_analysis_report(
        _candles(),
        symbol="ETH/USDT",
        timeframe="4h",
        entry_price=125.0,
        direction=direction,
    )
    plan = report["risk_plan"]

    assert plan["direction"] == direction
    assert stop_comparison(plan["stop_loss"], 125.0)
    assert target_comparison(plan["target"], 125.0)


def test_neutral_market_has_no_directional_risk_plan():
    flat = [
        [1_700_000_000_000 + i * 60_000, 10, 10, 10, 10, 0]
        for i in range(60)
    ]

    report = build_analysis_report(flat, symbol="BTC/USDT", timeframe="1m")

    assert report["momentum_bias"] == "neutral"
    assert report["risk_plan"] is None
    assert report["fibonacci_levels"] is None


def test_support_resistance_and_fibonacci_are_deterministic():
    prices = [10, 12, 9, 13, 10, 14, 11, 15, 10]

    levels = detect_support_resistance(prices, window=1, tolerance_pct=0.01)
    fibonacci = calculate_fibonacci_levels(prices)

    assert 9 in levels["support"]
    assert 15 in levels["resistance"]
    assert fibonacci["0.0%"] == 15
    assert fibonacci["100.0%"] == 9
    assert fibonacci["50.0%"] == 12


@pytest.mark.parametrize(
    ("direction", "expected_stop", "expected_target_1", "expected_target_2"),
    [
        ("long", 97, 106, 109),
        ("short", 103, 94, 91),
    ],
)
def test_trade_setup_uses_fixed_atr_stop_and_minimum_reward_ratios(
    direction, expected_stop, expected_target_1, expected_target_2,
):
    setup = calculate_trade_setup(100, direction, 2)

    assert setup["recommended_entry_price"] == 100
    assert setup["stop_loss"] == expected_stop
    assert setup["profit_target_1"] == expected_target_1
    assert setup["profit_target_2"] == expected_target_2
    assert setup["risk_reward_target_1"] == 2
    assert setup["risk_reward_target_2"] == 3


def test_input_validation_rejects_short_history_bad_ohlc_and_bad_options():
    with pytest.raises(AnalyticsError, match="52 candles"):
        calculate_indicators(_candles(51))

    malformed = _candles()
    malformed[10][2] = malformed[10][1] - 1
    with pytest.raises(AnalyticsError, match="high"):
        calculate_indicators(malformed)

    with pytest.raises(ValueError, match="risk_reward"):
        build_analysis_report(
            _candles(), symbol="BTC/USDT", timeframe="1h", risk_reward=0,
        )


class _FakeExchange:
    def __init__(self):
        self.closed = False
        self.calls = []

    def fetch_ohlcv(self, symbol, timeframe, since, limit):
        self.calls.append(("ohlcv", symbol, timeframe, since, limit))
        return _candles(limit)

    def fetch_order_book(self, symbol, limit):
        self.calls.append(("order_book", symbol, limit))
        return {
            "timestamp": 123,
            "bids": [[100.0, 2.0], [99.0, 3.0]],
            "asks": [[101.0, 1.0], [102.0, 4.0]],
        }

    def fetch_ticker(self, symbol):
        self.calls.append(("ticker", symbol))
        return {"symbol": symbol, "last": 100.5, "percentage": 2.0}

    def close(self):
        self.closed = True


def test_market_data_client_validates_and_returns_public_exchange_data():
    exchange = _FakeExchange()
    client = MarketDataClient(exchange=exchange)

    candles = client.fetch_ohlcv("btc/usdt", timeframe="1h", limit=60)
    book = client.fetch_order_book("BTC/USDT")
    ticker = client.fetch_ticker("BTC/USDT")
    report = build_live_analysis_report(
        client, symbol="BTC/USDT", timeframe="1h", limit=60, direction="long",
    )
    client.close()

    assert len(candles) == 60
    assert book["best_bid"] == 100
    assert book["best_ask"] == 101
    assert book["spread"] == 1
    assert book["spread_percent"] == pytest.approx(100 / 100.5)
    assert ticker["last"] == 100.5
    assert report["risk_plan"]["direction"] == "long"
    assert exchange.closed


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("fetch_ohlcv", ("../BTC",)),
        ("fetch_ohlcv", ("BTC/USDT", "invalid")),
        ("fetch_ohlcv", ("BTC/USDT", "1h", 0)),
        ("fetch_order_book", ("BTC/USDT", 0)),
    ],
)
def test_market_data_client_rejects_invalid_request_before_exchange_call(method, args):
    exchange = _FakeExchange()
    client = MarketDataClient(exchange=exchange)

    with pytest.raises(ValueError):
        getattr(client, method)(*args)
    assert exchange.calls == []


def test_market_data_client_wraps_exchange_errors():
    class BrokenExchange(_FakeExchange):
        def fetch_ticker(self, _symbol):
            raise TimeoutError("network detail should not be exposed")

    client = MarketDataClient(exchange=BrokenExchange())
    with pytest.raises(MarketDataError, match="TimeoutError"):
        client.fetch_ticker("BTC/USDT")


@pytest.mark.parametrize(
    ("method_name", "method_args", "expected_type"),
    [
        ("fetch_ohlcv", ("BTC/USDT",), list),
        ("fetch_order_book", ("BTC/USDT",), dict),
    ],
)
def test_market_data_client_retries_transient_candle_and_order_book_errors(
    method_name, method_args, expected_type,
):
    class FlakyExchange(_FakeExchange):
        def __init__(self):
            super().__init__()
            self.failures_remaining = 3

        def fetch_ohlcv(self, *args, **kwargs):
            if self.failures_remaining:
                self.failures_remaining -= 1
                raise ConnectionError("temporary network dropout")
            return super().fetch_ohlcv(*args, **kwargs)

        def fetch_order_book(self, *args, **kwargs):
            if self.failures_remaining:
                self.failures_remaining -= 1
                raise ConnectionError("temporary network dropout")
            return super().fetch_order_book(*args, **kwargs)

    exchange = FlakyExchange()
    delays = []
    client = MarketDataClient(
        exchange=exchange,
        retry_attempts=3,
        backoff_base=0.25,
        sleep=delays.append,
    )
    try:
        result = getattr(client, method_name)(*method_args)
    finally:
        client.close()

    assert isinstance(result, expected_type)
    assert delays == [0.25, 0.5, 1.0]
    assert exchange.failures_remaining == 0


@pytest.mark.parametrize("method_name", ["fetch_ohlcv", "fetch_order_book"])
def test_market_data_client_falls_back_to_kraken_immediately_on_timeout(method_name):
    class OfflineExchange(_FakeExchange):
        def __init__(self):
            super().__init__()
            self.failures = 0

        def fetch_ohlcv(self, *_args, **_kwargs):
            self.failures += 1
            raise TimeoutError("primary unavailable")

        def fetch_order_book(self, *_args, **_kwargs):
            self.failures += 1
            raise TimeoutError("primary unavailable")

    primary = OfflineExchange()
    fallback = _FakeExchange()
    client = MarketDataClient(
        exchange=primary,
        fallback_exchange=fallback,
        retry_attempts=2,
        backoff_base=0,
        sleep=lambda _delay: None,
    )
    try:
        if method_name == "fetch_ohlcv":
            result = client.fetch_ohlcv("BTC/USDT", timeframe="15m", limit=60)
        else:
            result = client.fetch_order_book("BTC/USDT")
        assert client.exchange_id == "kraken"
        assert isinstance(result, list if method_name == "fetch_ohlcv" else dict)
        assert primary.failures == 1
        assert primary.closed
    finally:
        client.close()


def test_market_data_client_reports_when_both_exchanges_exhaust_retries():
    class OfflineExchange(_FakeExchange):
        def fetch_ohlcv(self, *_args, **_kwargs):
            raise TimeoutError("offline")

    client = MarketDataClient(
        exchange=OfflineExchange(),
        fallback_exchange=OfflineExchange(),
        retry_attempts=1,
        backoff_base=0,
        sleep=lambda _delay: None,
    )

    with pytest.raises(MarketDataError, match="binance and kraken"):
        client.fetch_ohlcv("BTC/USDT")


def test_market_data_client_returns_recent_real_cache_after_both_timeout(
    monkeypatch,
):
    class TimeoutExchange(_FakeExchange):
        def fetch_ohlcv(self, *_args, **_kwargs):
            raise TimeoutError("socket read timed out")

    primary = _FakeExchange()
    fallback = TimeoutExchange()
    client = MarketDataClient(
        exchange=primary,
        fallback_exchange=fallback,
        retry_attempts=3,
        sleep=lambda _delay: None,
    )
    live_rows = client.fetch_ohlcv("BTC/USDT", timeframe="15m", limit=60)
    primary.fetch_ohlcv = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        TimeoutError("socket read timed out")
    )

    cached_rows = client.fetch_ohlcv("BTC/USDT", timeframe="15m", limit=60)

    assert cached_rows == live_rows
    assert client.last_fetch_metadata["source"] == "recent_cache"
    assert client.last_fetch_metadata["stale"] is True
    assert client.last_fetch_metadata["exchange"] == "binance"


def test_market_data_client_builds_rate_limited_10_second_exchange(monkeypatch):
    import sys
    from types import ModuleType

    configs = []

    def exchange_factory(config):
        configs.append(config)
        return _FakeExchange()

    fake_ccxt = ModuleType("ccxt")
    fake_ccxt.binance = exchange_factory
    monkeypatch.setitem(sys.modules, "ccxt", fake_ccxt)

    client = MarketDataClient(sleep=lambda _delay: None)
    client.close()

    assert configs[0]["timeout"] == 10_000
    assert configs[0]["enableRateLimit"] is True
    assert configs[0]["options"]["adjustForTimeDifference"] is True
    assert configs[0]["options"]["defaultType"] == "spot"
