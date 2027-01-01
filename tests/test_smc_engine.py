import json
import sys
from types import ModuleType, SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from core.crypto_mcp import CryptoMCPBridge
from core.smc_engine import analyze_smc
from core.vision_analyzer import VisionAnalysisError, analyze_chart_image


def _candles(count=52):
    rows = []
    for index in range(count):
        price = 100.0
        rows.append([
            1_700_000_000_000 + index * 60_000,
            price,
            price + 1,
            price - 1,
            price,
            10.0,
        ])
    return rows


def _bullish_break_candles():
    rows = _candles()
    rows[44] = [rows[44][0], 102, 105, 101, 103, 10]
    rows[50] = [rows[50][0], 103, 104, 101.5, 102, 10]
    rows[51] = [rows[51][0], 102, 107, 101.5, 106, 20]
    return rows


def _bearish_break_candles():
    rows = _candles()
    rows[44] = [rows[44][0], 98, 99, 95, 97, 10]
    rows[50] = [rows[50][0], 97, 99, 96, 98, 10]
    rows[51] = [rows[51][0], 98, 98.5, 93, 94, 20]
    return rows


def _order_book(direction="bullish"):
    bid_amount, ask_amount = (8.0, 1.0) if direction == "bullish" else (1.0, 8.0)
    return {
        "bids": [[100 - index, bid_amount] for index in range(10)],
        "asks": [[101 + index, ask_amount] for index in range(10)],
    }


@pytest.mark.parametrize(
    ("rows_factory", "direction", "expected_event"),
    [
        (_bullish_break_candles, "bullish", "bullish"),
        (_bearish_break_candles, "bearish", "bearish"),
    ],
)
def test_smc_detects_structure_and_structural_risk_parameters(
    rows_factory, direction, expected_event,
):
    result = analyze_smc(
        rows_factory(),
        symbol="BTC/USDT",
        timeframe="15m",
        order_book=_order_book(direction),
        higher_timeframe_ohlcv={
            "1h": rows_factory(),
            "4h": rows_factory(),
        },
    )

    assert result["market_structure"]["bias"] == direction
    assert result["market_structure"]["events"][-1]["direction"] == expected_event
    assert result["market_structure"]["events"][-1]["type"] == "bos"
    assert result["unmitigated_order_blocks"]
    plan = result["trade_scenario"]
    assert plan is not None
    assert plan["direction"] == direction
    assert plan["stop_loss"] < plan["entry_price"] if direction == "bullish" else (
        plan["stop_loss"] > plan["entry_price"]
    )
    assert plan["target_2r"] == pytest.approx(
        plan["entry_price"] + (1 if direction == "bullish" else -1) * plan["risk_per_unit"] * 2
    )
    assert plan["target_3r"] == pytest.approx(
        plan["entry_price"] + (1 if direction == "bullish" else -1) * plan["risk_per_unit"] * 3
    )
    if direction == "bullish":
        assert plan["stop_loss"] < plan["structural_invalidation_wick"]
    else:
        assert plan["stop_loss"] > plan["structural_invalidation_wick"]


def test_detects_unmitigated_bullish_fair_value_gap():
    rows = _candles(60)
    for index in range(49, len(rows)):
        price = 104 + (index - 49) * 0.1
        rows[index] = [
            rows[index][0], price, price + 1, price - 0.5, price + 0.3, 15,
        ]
    rows[49] = [rows[49][0], 103.5, 105, 103, 104, 15]
    rows[50] = [rows[50][0], 104, 105.5, 103.5, 104.5, 15]
    rows[51] = [rows[51][0], 104.5, 106, 104, 105, 15]

    result = analyze_smc(rows, symbol="ETH/USDT", timeframe="1h")
    matching = [
        gap for gap in result["unmitigated_fair_value_gaps"]
        if gap["direction"] == "bullish"
        and gap["zone_low"] == pytest.approx(101)
        and gap["zone_high"] == pytest.approx(103)
    ]

    assert matching
    assert matching[-1]["unmitigated"] is True
    assert matching[-1]["mitigated"] is False


def test_detects_bearish_fair_value_gap():
    rows = _candles(60)
    for index in range(49, len(rows)):
        price = 96 - (index - 49) * 0.1
        rows[index] = [
            rows[index][0], price, price + 0.5, price - 1, price - 0.3, 15,
        ]
    rows[49] = [rows[49][0], 96.5, 97, 96, 96.2, 15]
    rows[50] = [rows[50][0], 95.8, 96, 94.5, 95, 15]
    rows[51] = [rows[51][0], 94.8, 95.5, 94, 94.5, 15]

    result = analyze_smc(rows, symbol="ETH/USDT", timeframe="1h")
    assert any(
        gap["direction"] == "bearish"
        and gap["unmitigated"]
        and gap["zone_low"] == pytest.approx(97)
        and gap["zone_high"] == pytest.approx(99)
        for gap in result["unmitigated_fair_value_gaps"]
    )


def test_detects_change_of_character_after_an_established_bullish_break():
    rows = _candles(60)
    rows[20] = [rows[20][0], 102, 105, 101, 103, 10]
    rows[24] = [rows[24][0], 105, 107, 104, 106, 20]
    rows[30] = [rows[30][0], 98, 100, 95, 98, 10]
    rows[34] = [rows[34][0], 96, 97, 93, 94, 20]

    result = analyze_smc(rows, symbol="BTC/USDT", timeframe="15m")
    events = result["market_structure"]["events"]

    assert any(event["type"] == "bos" and event["direction"] == "bullish" for event in events)
    assert any(event["type"] == "choch" and event["direction"] == "bearish" for event in events)
    assert result["market_structure"]["bias"] == "bearish"


def test_equal_high_liquidity_pool_and_sweep_are_reported():
    rows = _candles()
    rows[20] = [rows[20][0], 109, 110, 108.5, 109.5, 10]
    rows[24] = [rows[24][0], 109, 110, 108.5, 109.5, 10]
    rows[30] = [rows[30][0], 109.5, 111, 109, 109.8, 20]

    result = analyze_smc(
        rows,
        symbol="BTC/USDT",
        timeframe="5m",
        swing_window=1,
        equal_tolerance_pct=0.001,
    )

    assert any(pool["type"] == "eqh" and pool["touch_count"] >= 2 for pool in result["liquidity_pools"])
    assert any(sweep["pool_type"] == "eqh" and sweep["direction"] == "bearish" for sweep in result["liquidity_sweeps"])


def test_smc_input_validation_fails_explicitly():
    with pytest.raises(ValueError, match="timeframe"):
        analyze_smc(_candles(), symbol="BTC/USDT", timeframe="")
    with pytest.raises(ValueError, match="equal_tolerance_pct"):
        analyze_smc(
            _candles(),
            symbol="BTC/USDT",
            timeframe="15m",
            equal_tolerance_pct=0.5,
        )


@pytest.mark.parametrize(
    ("direction", "expected_sign"),
    [("bullish", 1), ("bearish", -1)],
)
def test_order_book_imbalance_uses_top_ten_amounts_not_notional(
    direction, expected_sign,
):
    rows = _bullish_break_candles()
    result = analyze_smc(
        rows,
        symbol="BTC/USDT",
        timeframe="15m",
        order_book=_order_book(direction),
    )

    obi = result["order_flow"]["order_book_imbalance"]
    assert obi["ratio"] == pytest.approx(expected_sign * 7 / 9)
    assert -1 <= obi["ratio"] <= 1
    assert obi["bid_volume_top10"] == pytest.approx(80 if expected_sign > 0 else 10)
    assert obi["ask_volume_top10"] == pytest.approx(10 if expected_sign > 0 else 80)
    assert obi["bid_levels_used"] == 10
    assert obi["ask_levels_used"] == 10


@pytest.mark.parametrize(
    ("close_position", "expected_sign"),
    [(0.9, 1), (0.1, -1)],
)
def test_cvd_estimate_tracks_close_location_buying_or_selling_pressure(
    close_position, expected_sign,
):
    rows = []
    for index in range(52):
        low, high = 99.0, 101.0
        close = low + (high - low) * close_position
        rows.append([
            1_700_000_000_000 + index * 60_000,
            close,
            high,
            low,
            close,
            10.0,
        ])

    result = analyze_smc(
        rows,
        symbol="BTC/USDT",
        timeframe="15m",
        order_book=_order_book("bullish"),
    )
    cvd = result["order_flow"]["cumulative_volume_delta"]

    assert cvd["cumulative_delta_change"] * expected_sign > 0
    assert cvd["normalized_delta"] * expected_sign > 0
    assert "not exchange trade-by-trade" in cvd["limitation"]


def test_choppy_and_low_efficiency_regimes_filter_trade_scenarios():
    rows = _candles(60)
    rows[20] = [rows[20][0], 102, 105, 101, 103, 10]
    rows[24] = [rows[24][0], 105, 107, 104, 106, 20]
    result = analyze_smc(
        rows,
        symbol="BTC/USDT",
        timeframe="15m",
        order_book={
            "bids": [[100 - index, 100] for index in range(10)],
            "asks": [[101 + index, 100] for index in range(10)],
        },
    )

    assert result["volatility"]["regime"] == "high_entropy_chop"
    assert result["volatility"]["setup_allowed"] is False
    assert result["volatility"]["atr_14"] > 0
    assert result["volatility"]["true_range_latest"] > 0
    assert result["volatility"]["bollinger_band_width"] >= 0
    assert result["confluence"]["passed"] is False
    assert result["confluence"]["score"] < 80
    assert result["trade_scenario"] is None


def test_order_flow_and_volatility_metrics_are_weighted_into_trade_scenario():
    result = analyze_smc(
        _bullish_break_candles(),
        symbol="BTC/USDT",
        timeframe="15m",
        order_book=_order_book("bullish"),
        higher_timeframe_ohlcv={
            "1h": _bullish_break_candles(),
            "4h": _bullish_break_candles(),
        },
    )
    components = result["confluence"]["components"]

    assert result["confluence"]["passed"] is True
    assert result["trade_scenario"]["confluence_score"] == result["confluence"]["score"]
    assert set(components) == {
        "structure",
        "order_book_imbalance",
        "cumulative_volume_delta",
        "volatility_regime",
    }
    assert sum(component["weight"] for component in components.values()) == pytest.approx(1.0)
    assert result["trade_scenario"]["confluence_breakdown"] == components


def test_smc_native_tool_is_registered_and_uses_public_market_data(
    tmp_path, monkeypatch,
):
    import core.market_data_client as market_data_client

    class FakeMarketDataClient:
        def __init__(self):
            self.closed = False
            self.calls = []
            self.exchange_id = "binance"
            self.last_fetch_metadata = {}

        def fetch_ohlcv(self, symbol, *, timeframe, limit):
            self.calls.append((symbol, timeframe, limit))
            self.last_fetch_metadata = {
                "exchange": self.exchange_id,
                "source": "live",
                "stale": False,
                "age_seconds": 0.0,
            }
            return _bullish_break_candles()

        def fetch_order_book(self, symbol, limit):
            self.calls.append((symbol, "order_book", limit))
            self.exchange_id = "kraken"
            self.last_fetch_metadata = {
                "exchange": self.exchange_id,
                "source": "live",
                "stale": False,
                "age_seconds": 0.0,
            }
            return {
                "timestamp": 123,
                "bids": [[100 - index, 8] for index in range(10)],
                "asks": [[101 + index, 1] for index in range(10)],
            }

        def close(self):
            self.closed = True

    fake = FakeMarketDataClient()
    monkeypatch.setattr(market_data_client, "MarketDataClient", lambda: fake)
    config = tmp_path / "mcp_servers.json"
    config.write_text('{"servers":{}}', encoding="utf-8")
    bridge = CryptoMCPBridge(config)
    try:
        declarations = {item["name"]: item for item in bridge.get_tool_declarations()}
        assert "get_smc_analysis" in declarations
        assert declarations["get_smc_analysis"]["parameters"]["required"] == ["symbol"]

        report = json.loads(bridge.call(
            "get_smc_analysis",
            {"symbol": "BTCUSDT", "timeframe": "15m", "limit": 60},
        ))
        assert report["symbol"] == "BTC/USDT"
        assert report["trade_scenario"]["direction"] == "bullish"
        assert report["order_flow"]["order_book_imbalance"]["ratio"] > 0
        assert report["order_flow"]["cumulative_volume_delta"]["limitation"]
        assert report["volatility"]["regime"] == "trending"
        assert report["confluence"]["passed"] is True
        assert report["market_data_sources"] == {
            "candles": {
                "exchange": "binance",
                "source": "live",
                "stale": False,
                "age_seconds": 0.0,
            },
            "order_book": {
                "exchange": "kraken",
                "source": "live",
                "stale": False,
                "age_seconds": 0.0,
            },
        }
        assert fake.calls == [
            ("BTC/USDT", "15m", 60),
            ("BTC/USDT", "order_book", 20),
            ("BTC/USDT", "1h", 200),
            ("BTC/USDT", "4h", 200),
        ]
        assert fake.closed
    finally:
        bridge.close()


def test_smc_suppresses_15m_setup_when_1h_or_4h_bias_conflicts():
    result = analyze_smc(
        _bullish_break_candles(),
        symbol="BTC/USDT",
        timeframe="15m",
        order_book=_order_book("bullish"),
        higher_timeframe_ohlcv={
            "1h": _bullish_break_candles(),
            "4h": _bearish_break_candles(),
        },
    )

    assert result["market_structure"]["bias"] == "bullish"
    assert result["higher_timeframe_alignment"]["biases"] == {
        "1h": "bullish",
        "4h": "bearish",
    }
    assert result["higher_timeframe_alignment"]["aligned"] is False
    assert "HTF conflict" in result["higher_timeframe_alignment"]["reason"]
    assert result["trade_scenario"] is None


def test_smc_requires_both_higher_timeframes_for_intraday_setups():
    result = analyze_smc(
        _bullish_break_candles(),
        symbol="BTC/USDT",
        timeframe="15m",
        order_book=_order_book("bullish"),
        higher_timeframe_ohlcv={
            "1h": _bullish_break_candles(),
        },
    )

    assert result["higher_timeframe_alignment"]["biases"]["1h"] == "bullish"
    assert result["higher_timeframe_alignment"]["biases"]["4h"] == "unavailable"
    assert result["trade_scenario"] is None


def test_smc_stop_buffer_is_at_least_one_atr_and_total_risk_at_least_1_2_atr():
    result = analyze_smc(
        _bullish_break_candles(),
        symbol="BTC/USDT",
        timeframe="15m",
        order_book=_order_book("bullish"),
        higher_timeframe_ohlcv={
            "1h": _bullish_break_candles(),
            "4h": _bullish_break_candles(),
        },
    )
    plan = result["trade_scenario"]
    atr = result["atr_14"]

    assert plan["stop_buffer"] >= atr * 0.75
    assert plan["stop_buffer_atr_multiple"] >= 1.0
    assert plan["risk_per_unit"] >= atr * 1.2
    assert plan["take_profit_1"] == pytest.approx(plan["target_2r"])
    assert plan["take_profit_2"] == pytest.approx(plan["target_3r"])
    assert plan["risk_reward"] == {
        "take_profit_1": 2.0,
        "take_profit_2": 3.0,
    }


def test_smc_uses_nearby_opposing_hourly_liquidity_for_tp1_only_if_at_least_1_8r():
    hourly = _candles(60)
    hourly[20] = [hourly[20][0], 102, 110, 101, 103, 10]
    hourly[30] = [hourly[30][0], 103, 110, 102, 104, 10]
    hourly[51] = [hourly[51][0], 112, 113, 111, 112, 20]
    result = analyze_smc(
        _bullish_break_candles(),
        symbol="BTC/USDT",
        timeframe="15m",
        order_book=_order_book("bullish"),
        higher_timeframe_ohlcv={
            "1h": hourly,
            "4h": _bullish_break_candles(),
        },
    )
    plan = result["trade_scenario"]

    assert plan["tp1_reference"] == "nearest_opposing_1h_liquidity_pool"
    assert plan["take_profit_1"] == pytest.approx(110)
    assert plan["risk_reward"]["take_profit_1"] >= 1.8
    assert plan["take_profit_2"] == pytest.approx(plan["target_3r"])


def test_chart_screenshot_tool_uses_local_in_memory_vision_parser(
    tmp_path, monkeypatch,
):
    import actions.screen_processor as screen_processor
    import core.vision_analyzer as vision_analyzer

    image = _synthetic_chart_image()
    monkeypatch.setattr(vision_analyzer.shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        screen_processor,
        "_capture_screen",
        lambda: (image, "image/png"),
    )
    config = tmp_path / "mcp_servers.json"
    config.write_text('{"servers":{}}', encoding="utf-8")
    bridge = CryptoMCPBridge(config)
    try:
        declarations = {item["name"] for item in bridge.get_tool_declarations()}
        assert "analyze_chart_screenshot" in declarations
        report = json.loads(bridge.call("analyze_chart_screenshot", {}))
        assert report["source"] == "local chart image pixels"
        assert report["chart_geometry"]["detected_candle_count"] == 5
    finally:
        bridge.close()


def _synthetic_chart_image() -> bytes:
    import io

    image = Image.new("RGB", (240, 180), "#202020")
    draw = ImageDraw.Draw(image)
    colors = ["#18c77a", "#e34848", "#18c77a", "#e34848", "#18c77a"]
    heights = [(55, 85), (45, 70), (65, 105), (40, 72), (58, 95)]
    for index, ((top, bottom), color) in enumerate(zip(heights, colors)):
        x = 35 + index * 28
        draw.line((x + 3, top - 8, x + 3, bottom + 8), fill=color, width=2)
        draw.rectangle((x, top, x + 6, bottom), fill=color)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def test_chart_image_parser_returns_geometry_and_pixel_swings_without_guessing_prices(
    monkeypatch,
):
    import core.vision_analyzer as vision_analyzer

    monkeypatch.setattr(vision_analyzer.shutil, "which", lambda _name: None)
    result = analyze_chart_image(_synthetic_chart_image())

    assert result["chart_geometry"]["detected_candle_count"] == 5
    assert result["swing_highs"]
    assert result["swing_lows"]
    assert result["price_scale"]["numeric_prices_available"] is False
    assert all("price" not in item for item in result["swing_highs"])
    assert "pixel coordinates only" in result["limitations"][0]


def test_chart_image_parser_maps_swings_only_with_confident_scale_ocr(monkeypatch):
    import core.vision_analyzer as vision_analyzer

    fake_pytesseract = ModuleType("pytesseract")
    fake_pytesseract.Output = SimpleNamespace(DICT="dict")
    fake_pytesseract.image_to_data = lambda *_args, **_kwargs: {
        "text": ["100", "90"],
        "top": [0, 80],
        "height": [10, 10],
        "conf": ["95", "92"],
    }
    monkeypatch.setitem(sys.modules, "pytesseract", fake_pytesseract)
    monkeypatch.setattr(vision_analyzer.shutil, "which", lambda _name: "tesseract.exe")

    result = analyze_chart_image(_synthetic_chart_image())

    assert result["price_scale"]["numeric_prices_available"] is True
    assert result["price_scale"]["mapping"]["method"] == "linear interpolation from OCR labels"
    assert all("price" in point for point in result["swing_highs"])


def test_chart_image_parser_rejects_non_chart_or_invalid_input():
    with pytest.raises(VisionAnalysisError, match="decode"):
        analyze_chart_image(b"not an image")

    blank = Image.new("RGB", (100, 100), "black")
    with pytest.raises(VisionAnalysisError, match="candle"):
        analyze_chart_image(blank)
