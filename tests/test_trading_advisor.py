import pandas as pd
import pytest

from core import trading_advisor


def _indicator_frame(direction="long", *, volume_spike=True):
    count = 60
    up = direction == "long"
    return pd.DataFrame({
        "close": [100.0] * count,
        "volume": [20.0 if volume_spike else 10.0] * (count - 1)
        + [30.0 if volume_spike else 10.0],
        "ema_20": [12.0 if up else 8.0] * count,
        "ema_50": [10.0] * count,
        "sma_20": [13.0 if up else 7.0] * count,
        "sma_50": [10.0] * count,
        "rsi_14": [60.0 if up else 40.0] * count,
        "macd_histogram": (
            [0.4, 0.8] if up else [-0.4, -0.8]
        ) * (count // 2),
        "atr_14": [2.0] * count,
    })


def _book(bullish=True):
    if bullish:
        return {
            "bids": [[100.0, 100.0], [99.0, 20.0]],
            "asks": [[100.1, 1.0], [101.0, 1.0]],
            "spread_percent": 0.05,
        }
    return {
        "bids": [[100.0, 1.0], [99.0, 1.0]],
        "asks": [[100.1, 100.0], [101.0, 20.0]],
        "spread_percent": 0.05,
    }


def _patch_indicators(monkeypatch, direction="long", *, volume_spike=True):
    frame = _indicator_frame(direction, volume_spike=volume_spike)
    monkeypatch.setattr(
        trading_advisor,
        "calculate_indicators",
        lambda _candles: frame.copy(),
    )
    return frame


def test_full_bullish_confluence_returns_advisory_card_and_atr_risk(monkeypatch):
    _patch_indicators(monkeypatch, "long")

    result = trading_advisor.build_trade_advisory(
        symbol="BTC/USDT",
        ohlcv_1h=[[1, 1, 1, 1, 1, 1]],
        ohlcv_15m=[[1, 1, 1, 1, 1, 1]],
        ohlcv_4h=[[1, 1, 1, 1, 1, 1]],
        order_book=_book(),
        entry_price=100.0,
        account_equity=10_000,
        risk_fraction=0.01,
    )

    card = result["trade_advisory_card"]
    assert result["status"] == "advisory"
    assert result["confluence_score"] == 100
    assert card["direction"] == "long"
    assert card["entry_zone"] == {"low": 100.0, "high": 100.0}
    assert card["stop_loss"] == 97
    assert card["take_profit"] == 106
    assert card["risk_reward_ratio"] == 2
    assert "not financial advice" not in card["disclaimer"].casefold()
    assert card["risk_budget"] == 100
    assert card["position_size_units"] == pytest.approx(100 / 3)
    assert result["trade_evaluation_card"]["market_bias"] == "bullish"
    assert result["trade_evaluation_card"]["decision"] == "advisory"
    assert all(
        check["passed"]
        for check in result["trade_evaluation_card"]["validation_checks"]
    )
    assert {"rsi_14", "macd_histogram", "atr_14"}.issubset(
        result["trade_evaluation_card"]["indicators"]["1h"]
    )
    assert {
        key: value["weight"]
        for key, value in card["confluence_breakdown"].items()
    } == {
        "trend_alignment": 0.30,
        "momentum_oscillators": 0.30,
        "volume_order_book": 0.40,
    }


def test_bearish_confluence_returns_short_risk_levels(monkeypatch):
    _patch_indicators(monkeypatch, "short")

    result = trading_advisor.build_trade_advisory(
        symbol="ETH/USDT",
        ohlcv_1h=[],
        ohlcv_15m=[],
        ohlcv_4h=[],
        order_book=_book(False),
        entry_price=100,
    )

    card = result["trade_advisory_card"]
    assert card["direction"] == "short"
    assert card["stop_loss"] == 103
    assert card["take_profit"] == 94


def test_score_below_threshold_returns_required_no_trade_message(monkeypatch):
    _patch_indicators(monkeypatch, "long", volume_spike=False)
    # Flat, balanced market inputs leave both directions with weak scores.
    frame = _indicator_frame("long", volume_spike=False)
    frame["ema_20"] = frame["ema_50"] = 10.0
    frame["sma_20"] = frame["sma_50"] = 10.0
    frame["rsi_14"] = 50.0
    frame["macd_histogram"] = 0.0
    monkeypatch.setattr(trading_advisor, "calculate_indicators", lambda _data: frame.copy())
    neutral_book = {
        "bids": [[100.0, 10.0]],
        "asks": [[100.1, 10.0]],
        "spread_percent": 0.5,
    }

    result = trading_advisor.build_trade_advisory(
        symbol="BTC/USDT",
        ohlcv_1h=[],
        ohlcv_15m=[],
        ohlcv_4h=[],
        order_book=neutral_book,
    )

    assert result["status"] == "no_trade"
    assert result["confluence_score"] < 75
    assert result["message"] == trading_advisor.NO_HIGH_PROBABILITY_SETUP_MESSAGE
    assert result["trade_advisory_card"] is None
    assert result["trade_evaluation_card"]["decision"] == "wait"


def test_exact_75_percent_score_passes_the_advisory_gate(monkeypatch):
    frame = _indicator_frame()
    monkeypatch.setattr(
        trading_advisor,
        "calculate_indicators",
        lambda _data: frame.copy(),
    )
    original_evaluate = trading_advisor._evaluate_direction

    def score_at_threshold(indicators, metrics, direction):
        result = original_evaluate(indicators, metrics, direction)
        result["score"] = 75.0 if direction == "long" else 74.0
        return result

    monkeypatch.setattr(trading_advisor, "_evaluate_direction", score_at_threshold)
    result = trading_advisor.build_trade_advisory(
        symbol="BTC/USDT",
        ohlcv_1h=[],
        ohlcv_15m=[],
        ohlcv_4h=[],
        order_book=_book(),
    )

    assert result["status"] == "advisory"
    assert result["confluence_score"] == 75


def test_direction_tie_fails_closed_even_when_score_would_pass(monkeypatch):
    frame = _indicator_frame()
    monkeypatch.setattr(
        trading_advisor,
        "calculate_indicators",
        lambda _data: frame.copy(),
    )
    original_evaluate = trading_advisor._evaluate_direction

    def tied_scores(indicators, metrics, direction):
        result = original_evaluate(indicators, metrics, direction)
        result["score"] = 80.0
        return result

    monkeypatch.setattr(trading_advisor, "_evaluate_direction", tied_scores)
    result = trading_advisor.build_trade_advisory(
        symbol="BTC/USDT",
        ohlcv_1h=[],
        ohlcv_15m=[],
        ohlcv_4h=[],
        order_book=_book(),
    )

    assert result["status"] == "no_trade"
    assert result["message"] == trading_advisor.NO_TRADE_MESSAGE
    assert "tied" in result["reason"]


def test_mixed_timeframe_trend_and_momentum_fails_closed(monkeypatch):
    bullish, bearish = _indicator_frame("long"), _indicator_frame("short")
    frames = iter((bullish, bullish, bearish))
    monkeypatch.setattr(
        trading_advisor,
        "calculate_indicators",
        lambda _data: next(frames).copy(),
    )

    result = trading_advisor.build_trade_advisory(
        symbol="BTC/USDT",
        ohlcv_1h=[],
        ohlcv_15m=[],
        ohlcv_4h=[],
        order_book=_book(),
    )

    assert result["status"] == "no_trade"
    assert result["trade_evaluation_card"]["decision"] == "wait"
    assert "do not agree" in result["reason"]


def test_swing_advisory_fails_closed_when_4h_data_is_missing(monkeypatch):
    _patch_indicators(monkeypatch, "long")

    result = trading_advisor.build_trade_advisory(
        symbol="BTC/USDT",
        ohlcv_1h=[],
        ohlcv_15m=[],
        order_book=_book(),
    )

    assert result["status"] == "no_trade"
    assert result["message"] == trading_advisor.NO_HIGH_PROBABILITY_SETUP_MESSAGE
    assert result["trade_advisory_card"] is None


def test_live_advisory_fetches_both_timeframes_and_order_book(monkeypatch):
    _patch_indicators(monkeypatch)

    class FakeClient:
        def __init__(self):
            self.calls = []

        def fetch_ohlcv(self, symbol, *, timeframe, limit):
            self.calls.append(("ohlcv", symbol, timeframe, limit))
            return [[1, 1, 1, 1, 1, 1]]

        def fetch_order_book(self, symbol, *, limit):
            self.calls.append(("order_book", symbol, limit))
            return _book()

    client = FakeClient()
    result = trading_advisor.build_live_trade_advisory(
        client,
        symbol="BTC/USDT",
        account_equity=5000,
        risk_fraction=0.02,
    )

    assert result["status"] == "advisory"
    assert client.calls == [
        ("ohlcv", "BTC/USDT", "1h", 200),
        ("ohlcv", "BTC/USDT", "4h", 200),
        ("ohlcv", "BTC/USDT", "15m", 200),
        ("order_book", "BTC/USDT", 100),
    ]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("entry_price", True),
        ("entry_price", -1),
        ("account_equity", 0),
        ("risk_fraction", 1.5),
    ],
)
def test_advisory_rejects_invalid_price_or_risk_inputs(monkeypatch, field, value):
    _patch_indicators(monkeypatch)
    arguments = {
        "symbol": "BTC/USDT",
        "ohlcv_1h": [],
        "ohlcv_4h": [],
        "ohlcv_15m": [],
        "order_book": _book(),
    }
    arguments[field] = value

    with pytest.raises(ValueError):
        trading_advisor.build_trade_advisory(**arguments)


def test_invalid_or_empty_order_book_is_rejected(monkeypatch):
    _patch_indicators(monkeypatch)

    with pytest.raises(ValueError, match="non-empty bids and asks"):
        trading_advisor.build_trade_advisory(
            symbol="BTC/USDT",
            ohlcv_1h=[],
            ohlcv_15m=[],
            ohlcv_4h=[],
            order_book={"bids": [], "asks": []},
        )


def test_scalp_setup_suppresses_mixed_timeframe_trade_levels(monkeypatch):
    one_minute = _indicator_frame("long")
    fifteen_minute = _indicator_frame("short")
    one_hour = _indicator_frame("long")
    four_hour = _indicator_frame("long")
    frames = iter((one_minute, fifteen_minute, one_hour, four_hour))
    monkeypatch.setattr(
        trading_advisor,
        "calculate_indicators",
        lambda _candles: next(frames).copy(),
    )

    result = trading_advisor.build_scalp_trade_evaluation(
        symbol="BTC/USD",
        ohlcv_1m=[],
        ohlcv_15m=[],
        ohlcv_1h=[],
        ohlcv_4h=[],
        profit_target_usd=15,
    )

    card = result["trade_evaluation_card"]
    assert result["status"] == "no_trade"
    assert result["message"] == trading_advisor.NO_HIGH_PROBABILITY_SETUP_MESSAGE
    assert card["confluence_state"] == "mixed"
    assert card["risk_parameters"] is None
    assert result["trade_advisory_card"] is None


def test_scalp_setup_reports_htf_conflict_when_flat_frames_have_no_bias(monkeypatch):
    flat = _indicator_frame("long")
    flat["ema_20"] = flat["ema_50"] = 10.0
    flat["sma_20"] = flat["sma_50"] = 10.0
    flat["rsi_14"] = 50.0
    flat["macd_histogram"] = 0.0
    frames = iter((flat, flat, flat, flat))
    monkeypatch.setattr(
        trading_advisor,
        "calculate_indicators",
        lambda _candles: next(frames).copy(),
    )

    result = trading_advisor.build_scalp_trade_evaluation(
        symbol="BTC/USD",
        ohlcv_1m=[],
        ohlcv_15m=[],
        ohlcv_1h=[],
        ohlcv_4h=[],
    )

    assert result["status"] == "no_trade"
    assert result["message"] == trading_advisor.NO_HIGH_PROBABILITY_SETUP_MESSAGE
    assert result["trade_advisory_card"] is None
    assert result["trade_evaluation_card"]["market_bias"] == "mixed"


def test_scalp_setup_requires_1h_and_4h_alignment(monkeypatch):
    frames = iter((
        _indicator_frame("long"),
        _indicator_frame("long"),
        _indicator_frame("long"),
        _indicator_frame("short"),
    ))
    monkeypatch.setattr(
        trading_advisor,
        "calculate_indicators",
        lambda _candles: next(frames).copy(),
    )

    result = trading_advisor.build_scalp_trade_evaluation(
        symbol="BTC/USD",
        ohlcv_1m=[],
        ohlcv_15m=[],
        ohlcv_1h=[],
        ohlcv_4h=[],
    )

    assert result["status"] == "no_trade"
    assert result["message"] == trading_advisor.NO_HIGH_PROBABILITY_SETUP_MESSAGE
    assert result["trade_evaluation_card"]["risk_parameters"] is None
    assert result["trade_advisory_card"] is None


def test_scalp_setup_emits_levels_when_score_and_all_timeframes_align(monkeypatch):
    frames = iter(_indicator_frame("long") for _ in range(4))
    monkeypatch.setattr(
        trading_advisor,
        "calculate_indicators",
        lambda _candles: next(frames).copy(),
    )

    result = trading_advisor.build_scalp_trade_evaluation(
        symbol="BTC/USD",
        ohlcv_1m=[],
        ohlcv_15m=[],
        ohlcv_1h=[],
        ohlcv_4h=[],
        profit_target_usd=15,
    )

    assert result["status"] == "scalp_scenario"
    assert result["trade_evaluation_card"]["confluence_score"] >= 70
    assert result["trade_evaluation_card"]["confluence_state"] == "aligned"
    assert result["trade_evaluation_card"]["risk_parameters"]["entry_price"] == 100
    assert result["trade_advisory_card"]["direction"] == "long"


def test_scalp_setup_requires_minimum_confidence(monkeypatch):
    frames = iter(_indicator_frame("long") for _ in range(4))
    monkeypatch.setattr(
        trading_advisor,
        "calculate_indicators",
        lambda _candles: next(frames).copy(),
    )
    monkeypatch.setattr(
        trading_advisor,
        "_score_momentum",
        lambda _indicators, _direction: (0.0, {}),
    )

    result = trading_advisor.build_scalp_trade_evaluation(
        symbol="BTC/USD",
        ohlcv_1m=[],
        ohlcv_15m=[],
        ohlcv_1h=[],
        ohlcv_4h=[],
    )

    assert result["status"] == "no_trade"
    assert result["trade_evaluation_card"]["confluence_score"] < 70
    assert result["trade_evaluation_card"]["risk_parameters"] is None
    assert result["trade_advisory_card"] is None
