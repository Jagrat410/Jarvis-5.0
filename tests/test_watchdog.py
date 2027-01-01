import asyncio

import pytest

from core import watchdog


def _candles(count=70):
    rows = []
    price = 100.0
    for index in range(count):
        price += 0.2 + (index % 3) * 0.03
        rows.append([
            1_700_000_000_000 + index * 60_000,
            price - 0.1,
            price + 0.5,
            price - 0.5,
            price,
            10.0 + index,
        ])
    return rows


class FakeMarketClient:
    def __init__(self):
        self.calls = []
        self.closed = False

    def fetch_ohlcv(self, symbol, *, timeframe, limit):
        self.calls.append(("ohlcv", symbol, timeframe, limit))
        return _candles(limit)

    def fetch_order_book(self, symbol, *, limit):
        self.calls.append(("book", symbol, limit))
        return {
            "bids": [[100.0, 10.0]],
            "asks": [[100.1, 10.0]],
            "spread_percent": 0.1,
        }

    def close(self):
        self.closed = True


class FakeNotifier:
    def __init__(self):
        self.cards = []

    def send(self, card):
        self.cards.append(card)


def _mock_advisory(score):
    return {
        "status": "advisory" if score >= 75 else "no_trade",
        "confluence_score": score,
        "trade_advisory_card": ({
            "symbol": "BTC/USDT",
            "direction": "long",
            "entry_price": 100.0,
            "stop_loss": 98.0,
            "profit_target_1": 104.0,
            "profit_target_2": 106.0,
        } if score >= 75 else None),
    }


@pytest.mark.parametrize("score,expected_alerts", [(74.99, 0), (75, 1), (91, 1)])
def test_watchdog_alerts_only_at_or_above_75_percent(monkeypatch, score, expected_alerts):
    client, notifier = FakeMarketClient(), FakeNotifier()
    monkeypatch.setattr(
        watchdog,
        "build_trade_advisory",
        lambda **_kwargs: _mock_advisory(score),
    )
    monitor = watchdog.CryptoWatchdog(
        symbols=["BTC/USDT"],
        market_client=client,
        notifier=notifier,
    )

    alerts = asyncio.run(monitor.poll_once())

    assert len(alerts) == expected_alerts
    assert len(notifier.cards) == expected_alerts
    if expected_alerts:
        card = notifier.cards[0]
        assert card["direction"] == "long"
        assert card["entry_price"] == 100
        assert card["stop_loss"] == 98
        assert card["profit_target_1"] == 104
        assert card["confluence_score"] == score
    monitor.close()
    assert client.closed


def test_watchdog_fetches_higher_and_execution_timeframes_depth_and_parses_timestamp(monkeypatch):
    client, notifier = FakeMarketClient(), FakeNotifier()
    monkeypatch.setattr(
        watchdog,
        "build_trade_advisory",
        lambda **_kwargs: _mock_advisory(80),
    )
    monitor = watchdog.CryptoWatchdog(
        symbols=["BTC/USDT"],
        market_client=client,
        notifier=notifier,
    )

    alerts = asyncio.run(monitor.poll_once())

    assert client.calls == [
        ("ohlcv", "BTC/USDT", "1h", 200),
        ("ohlcv", "BTC/USDT", "4h", 200),
        ("ohlcv", "BTC/USDT", "15m", 200),
        ("book", "BTC/USDT", 100),
    ]
    assert len(alerts) == 1
    assert alerts[0]["status"] == "high_confidence_setup"
    assert alerts[0]["observed_at"]
    monitor.close()


def test_watchdog_deduplicates_same_direction_within_same_15m_candle(monkeypatch):
    client, notifier = FakeMarketClient(), FakeNotifier()
    monkeypatch.setattr(
        watchdog,
        "build_trade_advisory",
        lambda **_kwargs: _mock_advisory(80),
    )
    monitor = watchdog.CryptoWatchdog(
        symbols=["BTC/USDT"],
        market_client=client,
        notifier=notifier,
    )

    assert len(asyncio.run(monitor.poll_once())) == 1
    assert asyncio.run(monitor.poll_once()) == []
    assert len(notifier.cards) == 1
    monitor.close()


def test_watchdog_does_not_stop_other_pairs_when_one_fetch_fails(monkeypatch, caplog):
    client, notifier = FakeMarketClient(), FakeNotifier()
    original = client.fetch_ohlcv

    def fetch(symbol, *, timeframe, limit):
        if symbol == "BAD/USDT":
            raise RuntimeError("exchange unavailable")
        return original(symbol, timeframe=timeframe, limit=limit)

    client.fetch_ohlcv = fetch
    monkeypatch.setattr(
        watchdog,
        "build_trade_advisory",
        lambda **_kwargs: _mock_advisory(80),
    )
    monitor = watchdog.CryptoWatchdog(
        symbols=["BAD/USDT", "BTC/USDT"],
        market_client=client,
        notifier=notifier,
    )

    alerts = asyncio.run(monitor.poll_once())

    assert len(alerts) == 1
    assert alerts[0]["symbol"] == "BTC/USDT"
    assert "Watchdog market check failed for BAD/USDT" in caplog.text
    monitor.close()


@pytest.mark.parametrize("interval", [1, 59, 301, True])
def test_watchdog_rejects_poll_intervals_outside_one_to_five_minutes(interval):
    with pytest.raises(ValueError, match="60 through 300"):
        watchdog.CryptoWatchdog(
            symbols=["BTC/USDT"],
            interval_seconds=interval,
            market_client=FakeMarketClient(),
        )


def test_watchdog_uses_real_indicator_pipeline_for_mock_candles():
    client = FakeMarketClient()
    notifier = FakeNotifier()
    monitor = watchdog.CryptoWatchdog(
        symbols=["BTC/USDT"],
        market_client=client,
        notifier=notifier,
    )

    result = monitor._evaluate_symbol("BTC/USDT")

    assert result["status"] in {"advisory", "no_trade"}
    assert result["_last_15m_candle"] == _candles(200)[-1][0]
    monitor.close()
