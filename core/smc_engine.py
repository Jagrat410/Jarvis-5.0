"""Deterministic, read-only Smart Money Concepts analysis for OHLCV candles."""

from __future__ import annotations

import math
import re
from typing import Any

from core.trading_analytics import AnalyticsError, normalize_ohlcv

SMC_MIN_CONFLUENCE_SCORE = 80.0
SMC_CONFLUENCE_WEIGHTS = {
    "structure": 0.40,
    "order_book_imbalance": 0.20,
    "cumulative_volume_delta": 0.25,
    "volatility_regime": 0.15,
}
SMC_STOP_BUFFER_ATR_MULTIPLE = 1.0
SMC_MIN_TOTAL_RISK_ATR_MULTIPLE = 1.2
SMC_TP1_MIN_LIQUIDITY_R = 1.8


def _finite(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise AnalyticsError("OHLCV prices must be finite numbers.") from exc
    if not math.isfinite(number):
        raise AnalyticsError("OHLCV prices must be finite numbers.")
    return number


def _timestamp(frame: Any, index: int) -> str | int:
    value = frame.index[index]
    return value.isoformat() if hasattr(value, "isoformat") else int(index)


def _confirmed_swings(frame: Any, window: int) -> tuple[list[dict], list[dict]]:
    highs: list[dict] = []
    lows: list[dict] = []
    high_values = frame["high"].tolist()
    low_values = frame["low"].tolist()
    for index in range(window, len(frame) - window):
        high_left = high_values[index - window:index]
        high_right = high_values[index + 1:index + window + 1]
        low_left = low_values[index - window:index]
        low_right = low_values[index + 1:index + window + 1]
        if (
            high_values[index] >= max(high_left + high_right)
            and (
                high_values[index] > max(high_left)
                or high_values[index] > max(high_right)
            )
        ):
            highs.append({
                "index": index,
                "price": _finite(high_values[index]),
                "timestamp": _timestamp(frame, index),
            })
        if (
            low_values[index] <= min(low_left + low_right)
            and (
                low_values[index] < min(low_left)
                or low_values[index] < min(low_right)
            )
        ):
            lows.append({
                "index": index,
                "price": _finite(low_values[index]),
                "timestamp": _timestamp(frame, index),
            })
    return highs, lows


def _structure_events(frame: Any, window: int) -> tuple[list[dict], str, list[dict], list[dict]]:
    swing_highs, swing_lows = _confirmed_swings(frame, window)
    high_by_confirmation = {
        swing["index"] + window: swing for swing in swing_highs
    }
    low_by_confirmation = {
        swing["index"] + window: swing for swing in swing_lows
    }
    last_high = last_low = None
    consumed_highs: set[int] = set()
    consumed_lows: set[int] = set()
    bias = "neutral"
    events = []

    for index in range(len(frame)):
        if index in high_by_confirmation:
            last_high = high_by_confirmation[index]
        if index in low_by_confirmation:
            last_low = low_by_confirmation[index]
        close = _finite(frame["close"].iloc[index])

        if last_high and last_high["index"] not in consumed_highs and close > last_high["price"]:
            previous_bias = bias
            kind = "choch" if previous_bias == "bearish" else "bos"
            events.append({
                "type": kind,
                "direction": "bullish",
                "level": last_high["price"],
                "level_timestamp": last_high["timestamp"],
                "timestamp": _timestamp(frame, index),
                "index": index,
                "close": close,
            })
            consumed_highs.add(last_high["index"])
            bias = "bullish"
        elif last_low and last_low["index"] not in consumed_lows and close < last_low["price"]:
            previous_bias = bias
            kind = "choch" if previous_bias == "bullish" else "bos"
            events.append({
                "type": kind,
                "direction": "bearish",
                "level": last_low["price"],
                "level_timestamp": last_low["timestamp"],
                "timestamp": _timestamp(frame, index),
                "index": index,
                "close": close,
            })
            consumed_lows.add(last_low["index"])
            bias = "bearish"

    return events, bias, swing_highs, swing_lows


def _order_blocks(frame: Any, events: list[dict], atr: float) -> list[dict]:
    result = []
    opens = frame["open"].tolist()
    highs = frame["high"].tolist()
    lows = frame["low"].tolist()
    closes = frame["close"].tolist()
    for event in events:
        direction = event["direction"]
        event_index = event["index"]
        opposite = None
        for index in range(event_index - 1, max(-1, event_index - 11), -1):
            is_opposite = (
                closes[index] < opens[index]
                if direction == "bullish"
                else closes[index] > opens[index]
            )
            if is_opposite:
                opposite = index
                break
        if opposite is None:
            continue

        zone_low = _finite(lows[opposite] if direction == "bullish" else opens[opposite])
        zone_high = _finite(opens[opposite] if direction == "bullish" else highs[opposite])
        # A block is formed by the break event; the break candle itself is not
        # treated as a later mitigation/retest.
        later = frame.iloc[event_index + 1:]
        mitigated = (
            bool((later["low"] <= zone_high).any())
            if direction == "bullish"
            else bool((later["high"] >= zone_low).any())
        )
        result.append({
            "type": "order_block",
            "direction": direction,
            "zone_low": zone_low,
            "zone_high": zone_high,
            "candle_timestamp": _timestamp(frame, opposite),
            "break_timestamp": event["timestamp"],
            "mitigated": mitigated,
            "unmitigated": not mitigated,
            "invalidation_wick": zone_low if direction == "bullish" else zone_high,
            "atr_reference": atr,
        })
    return result


def _fair_value_gaps(frame: Any) -> list[dict]:
    result = []
    for index in range(2, len(frame)):
        high_two_back = _finite(frame["high"].iloc[index - 2])
        low_two_back = _finite(frame["low"].iloc[index - 2])
        low_now = _finite(frame["low"].iloc[index])
        high_now = _finite(frame["high"].iloc[index])
        if low_now > high_two_back:
            direction = "bullish"
            zone_low, zone_high = high_two_back, low_now
            mitigated = bool((frame["low"].iloc[index + 1:] <= zone_high).any())
        elif high_now < low_two_back:
            direction = "bearish"
            zone_low, zone_high = high_now, low_two_back
            mitigated = bool((frame["high"].iloc[index + 1:] >= zone_low).any())
        else:
            continue
        result.append({
            "type": "fair_value_gap",
            "direction": direction,
            "zone_low": zone_low,
            "zone_high": zone_high,
            "timestamp": _timestamp(frame, index),
            "index": index,
            "mitigated": mitigated,
            "unmitigated": not mitigated,
        })
    return result


def _liquidity_pools_and_sweeps(
    frame: Any,
    swing_highs: list[dict],
    swing_lows: list[dict],
    tolerance_pct: float,
) -> tuple[list[dict], list[dict]]:
    pools = []
    for label, swings in (("eqh", swing_highs), ("eql", swing_lows)):
        groups: list[list[dict]] = []
        for swing in swings:
            group = next(
                (
                    candidate for candidate in groups
                    if abs(swing["price"] - sum(item["price"] for item in candidate) / len(candidate))
                    <= swing["price"] * tolerance_pct
                ),
                None,
            )
            if group is None:
                groups.append([swing])
            else:
                group.append(swing)
        for group in groups:
            if len(group) < 2:
                continue
            level = sum(item["price"] for item in group) / len(group)
            pools.append({
                "type": label,
                "level": level,
                "touch_count": len(group),
                "timestamps": [item["timestamp"] for item in group],
            })

    sweeps = []
    for pool in pools:
        start = max(
            (
                next(
                    (i for i in range(len(frame)) if _timestamp(frame, i) == stamp),
                    0,
                )
                for stamp in pool["timestamps"]
            ),
            default=0,
        )
        for index in range(start + 1, len(frame)):
            high = _finite(frame["high"].iloc[index])
            low = _finite(frame["low"].iloc[index])
            close = _finite(frame["close"].iloc[index])
            distance = pool["level"] * tolerance_pct
            swept = (
                high > pool["level"] + distance and close < pool["level"]
                if pool["type"] == "eqh"
                else low < pool["level"] - distance and close > pool["level"]
            )
            if swept:
                sweeps.append({
                    "pool_type": pool["type"],
                    "direction": "bearish" if pool["type"] == "eqh" else "bullish",
                    "level": pool["level"],
                    "timestamp": _timestamp(frame, index),
                    "wick_extreme": high if pool["type"] == "eqh" else low,
                })
    return pools, sweeps


def _order_flow_summary(
    frame: Any,
    order_book: dict | None,
    *,
    window: int = 20,
) -> dict[str, Any]:
    recent = frame.tail(window)
    candle_ranges = recent["high"] - recent["low"]
    close_position = (
        (recent["close"] - recent["low"]) / candle_ranges.replace(0, float("nan"))
    ).fillna(0.5)
    signed_delta = (
        recent["volume"] * (2 * close_position - 1)
    )
    total_volume = _finite(recent["volume"].sum())
    signed_volume = _finite(signed_delta.sum())
    cumulative = signed_delta.cumsum()
    cvd_first = 0.0
    cvd_last = _finite(cumulative.iloc[-1]) if len(cumulative) else 0.0
    cvd_change = cvd_last - cvd_first
    cvd_ratio = cvd_change / total_volume if total_volume > 0 else 0.0
    summary: dict[str, Any] = {
        "cumulative_volume_delta": {
            "method": "OHLCV close-location estimate: volume * (2 * (close-low)/(high-low) - 1)",
            "signed_delta": signed_volume,
            "cumulative_delta_start": cvd_first,
            "cumulative_delta_end": cvd_last,
            "cumulative_delta_change": cvd_change,
            "normalized_delta": cvd_ratio,
            "total_volume": total_volume,
            "window_candles": len(recent),
            "limitation": "Estimated from candle price location; not exchange trade-by-trade aggressor delta.",
        },
        "order_book_imbalance": None,
        "order_book": None,
    }
    if order_book is None:
        return summary
    if not isinstance(order_book, dict):
        raise ValueError("order_book must be a mapping.")

    def depth(levels: Any) -> tuple[float, float]:
        if not isinstance(levels, list):
            raise ValueError("order-book bids and asks must be lists.")
        notional = 0.0
        volume = 0.0
        for level in levels[:10]:
            if not isinstance(level, (list, tuple)) or len(level) < 2:
                raise ValueError("order-book levels must contain price and amount.")
            price, amount = _finite(level[0]), _finite(level[1])
            if price <= 0 or amount < 0:
                raise ValueError("order-book prices must be positive and amounts non-negative.")
            notional += price * amount
            volume += amount
        return volume, notional

    bids, asks = order_book.get("bids"), order_book.get("asks")
    bid_volume, bid_notional = depth(bids)
    ask_volume, ask_notional = depth(asks)
    best_bid = _finite(bids[0][0]) if bids else None
    best_ask = _finite(asks[0][0]) if asks else None
    if best_bid is not None and best_ask is not None and best_ask < best_bid:
        raise ValueError("order book is crossed.")
    total_depth = bid_notional + ask_notional
    total_volume = bid_volume + ask_volume
    obi = (
        (bid_volume - ask_volume) / total_volume
        if total_volume > 0
        else None
    )
    spread = best_ask - best_bid if best_bid is not None and best_ask is not None else None
    summary["order_book_imbalance"] = {
        "formula": "(sum(top 10 bid amounts) - sum(top 10 ask amounts)) / total amount",
        "bid_volume_top10": bid_volume,
        "ask_volume_top10": ask_volume,
        "ratio": obi,
        "range": [-1.0, 1.0],
        "bid_levels_used": min(10, len(bids)),
        "ask_levels_used": min(10, len(asks)),
    }
    summary["order_book"] = {
        "best_bid": best_bid,
        "best_ask": best_ask,
        "spread": spread,
        "spread_percent": (
            spread / ((best_ask + best_bid) / 2) * 100
            if spread is not None and best_ask + best_bid > 0
            else None
        ),
        "bid_depth_notional_top10": bid_notional,
        "ask_depth_notional_top10": ask_notional,
        "notional_depth_imbalance": (
            (bid_notional - ask_notional) / total_depth
            if total_depth > 0
            else 0.0
        ),
        "timestamp": order_book.get("timestamp"),
    }
    return summary


def _volatility_summary(frame: Any, atr_window: int = 14) -> dict[str, Any]:
    import pandas as pd
    previous_close = frame["close"].shift(1)
    true_range = pd.concat(
        [
            frame["high"] - frame["low"],
            (frame["high"] - previous_close).abs(),
            (frame["low"] - previous_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr = true_range.rolling(atr_window, min_periods=atr_window).mean()
    atr_value = _finite(atr.iloc[-1])
    close = _finite(frame["close"].iloc[-1])
    atr_percent = atr_value / close if close > 0 else 0.0

    middle = frame["close"].rolling(20, min_periods=20).mean()
    deviation = frame["close"].rolling(20, min_periods=20).std(ddof=0)
    upper, lower = middle + 2 * deviation, middle - 2 * deviation
    band_width = (
        (upper / middle - lower / middle)
        .replace([float("inf"), -float("inf")], float("nan"))
    )
    current_band_width = (
        _finite(band_width.iloc[-1])
        if not pd.isna(band_width.iloc[-1])
        else 0.0
    )
    historical_width = band_width.dropna().tail(50)
    width_baseline = (
        _finite(historical_width.median())
        if len(historical_width)
        else current_band_width
    )
    width_ratio = (
        current_band_width / width_baseline
        if width_baseline > 0
        else 1.0
    )

    atr_history = atr.dropna().tail(50)
    atr_baseline = _finite(atr_history.median()) if len(atr_history) else atr_value
    atr_ratio = atr_value / atr_baseline if atr_baseline > 0 else 1.0
    close_changes = frame["close"].diff().tail(20).abs()
    path_length = _finite(close_changes.sum()) if len(close_changes) else 0.0
    net_move = abs(_finite(frame["close"].iloc[-1]) - _finite(frame["close"].iloc[-21]))
    efficiency_ratio = net_move / path_length if path_length > 0 else 0.0

    if efficiency_ratio < 0.25 or (
        efficiency_ratio < 0.35 and width_ratio < 0.5
    ):
        regime = "high_entropy_chop"
        regime_score = 0.0
        setup_allowed = False
        reason = "Directional efficiency is low, indicating high-entropy chop."
    elif atr_ratio > 2.5 or width_ratio > 2.5:
        regime = "extreme_volatility"
        regime_score = 20.0
        setup_allowed = False
        reason = "ATR or Bollinger width is more than 2.5x its recent median."
    elif atr_ratio < 0.5 or width_ratio < 0.35:
        regime = "low_volatility"
        regime_score = 40.0
        setup_allowed = False
        reason = "ATR or Bollinger width is compressed versus its recent median."
    elif efficiency_ratio >= 0.35:
        regime = "trending"
        regime_score = 100.0
        setup_allowed = True
        reason = None
    else:
        regime = "transition"
        regime_score = 60.0
        setup_allowed = True
        reason = None

    return {
        "true_range_latest": _finite(true_range.iloc[-1]),
        "atr_14": atr_value,
        "atr_percent_of_price": atr_percent,
        "atr_ratio_vs_recent_median": atr_ratio,
        "bollinger_band_width": current_band_width,
        "bollinger_width_ratio_vs_recent_median": width_ratio,
        "directional_efficiency_ratio_20": efficiency_ratio,
        "regime": regime,
        "regime_score": regime_score,
        "setup_allowed": setup_allowed,
        "filter_reason": reason,
        "window_candles": 20,
        "atr_window": atr_window,
    }


def _atr14(frame: Any) -> float:
    previous_close = frame["close"].shift(1)
    true_range = frame["high"] - frame["low"]
    true_range = true_range.combine((frame["high"] - previous_close).abs(), max)
    true_range = true_range.combine((frame["low"] - previous_close).abs(), max)
    return _finite(true_range.tail(14).mean())


def _timeframe_minutes(timeframe: str) -> int | None:
    match = re.fullmatch(r"(\d+)(m|h|d)", timeframe.strip().lower())
    if not match:
        return None
    amount = int(match.group(1))
    multiplier = {"m": 1, "h": 60, "d": 1440}[match.group(2)]
    return amount * multiplier


def _higher_timeframe_alignment(
    direction: str,
    frames: dict[str, Any],
    swing_window: int,
) -> dict[str, Any]:
    biases = {}
    for timeframe in ("1h", "4h"):
        frame = frames.get(timeframe)
        if frame is None:
            biases[timeframe] = "unavailable"
        else:
            _, bias, _, _ = _structure_events(frame, swing_window)
            biases[timeframe] = bias
    aligned = all(
        biases[timeframe] == direction
        for timeframe in ("1h", "4h")
    )
    return {
        "required": True,
        "aligned": aligned,
        "entry_direction": direction,
        "biases": biases,
        "reason": (
            None
            if aligned
            else "No high-probability setup (HTF conflict): 1h and 4h "
            "structure must both confirm the entry direction."
        ),
    }


def _confluence(
    bias: str,
    order_flow: dict[str, Any],
    volatility: dict[str, Any],
) -> dict[str, Any]:
    if bias not in {"bullish", "bearish"}:
        return {
            "score": 0.0,
            "threshold": SMC_MIN_CONFLUENCE_SCORE,
            "weights": dict(SMC_CONFLUENCE_WEIGHTS),
            "components": {},
            "passed": False,
            "filter_reason": "Market structure has no directional bias.",
        }

    sign = 1.0 if bias == "bullish" else -1.0
    obi = order_flow.get("order_book_imbalance")
    cvd = order_flow["cumulative_volume_delta"]
    obi_ratio = (
        float(obi["ratio"])
        if obi is not None and obi["ratio"] is not None
        else None
    )
    cvd_ratio = float(cvd["normalized_delta"])
    structure_score = 100.0
    obi_score = (
        max(0.0, min(100.0, (1.0 + sign * obi_ratio) * 50.0))
        if obi_ratio is not None
        else 0.0
    )
    cvd_score = max(0.0, min(100.0, (1.0 + sign * cvd_ratio) * 50.0))
    regime_score = float(volatility["regime_score"])
    scores = {
        "structure": structure_score,
        "order_book_imbalance": obi_score,
        "cumulative_volume_delta": cvd_score,
        "volatility_regime": regime_score,
    }
    weighted = sum(
        scores[name] * weight
        for name, weight in SMC_CONFLUENCE_WEIGHTS.items()
    )
    reasons = []
    if obi_ratio is None:
        reasons.append("Order-book imbalance is unavailable.")
    if not volatility["setup_allowed"]:
        reasons.append(volatility["filter_reason"])
    if weighted < SMC_MIN_CONFLUENCE_SCORE:
        reasons.append(
            f"Weighted confluence {weighted:.2f} is below "
            f"{SMC_MIN_CONFLUENCE_SCORE:.0f}."
        )
    components = {
        name: {
            "score": round(scores[name], 2),
            "weight": weight,
            "weighted_score": round(scores[name] * weight, 2),
        }
        for name, weight in SMC_CONFLUENCE_WEIGHTS.items()
    }
    return {
        "direction": bias,
        "score": round(weighted, 2),
        "threshold": SMC_MIN_CONFLUENCE_SCORE,
        "weights": {
            name: component["weight"]
            for name, component in components.items()
        },
        "components": components,
        "passed": (
            weighted >= SMC_MIN_CONFLUENCE_SCORE
            and volatility["setup_allowed"]
            and obi_ratio is not None
        ),
        "filter_reason": "; ".join(reasons) if reasons else None,
    }


def _trade_plan(
    frame: Any,
    bias: str,
    order_blocks: list[dict],
    gaps: list[dict],
    atr: float,
    confluence: dict[str, Any],
    *,
    hourly_frame: Any | None = None,
) -> dict[str, Any] | None:
    if (
        bias not in {"bullish", "bearish"}
        or not math.isfinite(atr)
        or atr <= 0
        or not confluence["passed"]
    ):
        return None
    direction = bias
    current_price = _finite(frame["close"].iloc[-1])
    zones = [
        zone for zone in order_blocks + gaps
        if zone["direction"] == direction and zone["unmitigated"]
    ]
    if not zones:
        return None
    zone = min(
        zones,
        key=lambda item: abs(
            (item["zone_low"] + item["zone_high"]) / 2 - current_price
        ),
    )
    entry_low, entry_high = zone["zone_low"], zone["zone_high"]
    entry = (entry_low + entry_high) / 2
    distance_to_invalidation = (
        entry - entry_low if direction == "bullish" else entry_high - entry
    )
    buffer = max(
        atr * SMC_STOP_BUFFER_ATR_MULTIPLE,
        atr * SMC_MIN_TOTAL_RISK_ATR_MULTIPLE - distance_to_invalidation,
        current_price * 1e-8,
    )
    stop = entry_low - buffer if direction == "bullish" else entry_high + buffer
    risk = abs(entry - stop)
    sign = 1 if direction == "bullish" else -1
    target_2r = entry + sign * risk * 2
    target_3r = entry + sign * risk * 3
    take_profit_1 = target_2r
    tp1_reference = "2R"
    tp1_r_multiple = 2.0
    if hourly_frame is not None:
        hourly_highs, hourly_lows = _confirmed_swings(hourly_frame, 3)
        pools, _ = _liquidity_pools_and_sweeps(
            hourly_frame,
            hourly_highs,
            hourly_lows,
            tolerance_pct=0.001,
        )
        opposing_pool_type = "eqh" if direction == "bullish" else "eql"
        eligible_pools = [
            pool["level"]
            for pool in pools
            if pool["type"] == opposing_pool_type
            and (
                pool["level"] > entry
                if direction == "bullish"
                else pool["level"] < entry
            )
        ]
        if eligible_pools:
            nearest_pool = (
                min(eligible_pools)
                if direction == "bullish"
                else max(eligible_pools)
            )
            pool_r_multiple = abs(nearest_pool - entry) / risk
            if pool_r_multiple >= SMC_TP1_MIN_LIQUIDITY_R:
                take_profit_1 = nearest_pool
                tp1_reference = "nearest_opposing_1h_liquidity_pool"
                tp1_r_multiple = pool_r_multiple
    return {
        "direction": direction,
        "entry_zone": {"low": entry_low, "high": entry_high},
        "entry_price": entry,
        "entry_reference": zone["type"],
        "structural_invalidation_wick": (
            entry_low if direction == "bullish" else entry_high
        ),
        "stop_loss": stop,
        "stop_buffer": buffer,
        "stop_buffer_atr": atr,
        "stop_buffer_atr_multiple": buffer / atr,
        "risk_per_unit": risk,
        "minimum_total_risk_atr_multiple": SMC_MIN_TOTAL_RISK_ATR_MULTIPLE,
        "target_2r": target_2r,
        "target_3r": target_3r,
        "take_profit_1": take_profit_1,
        "take_profit_2": target_3r,
        "tp1_reference": tp1_reference,
        "risk_reward": {
            "take_profit_1": round(tp1_r_multiple, 2),
            "take_profit_2": 3.0,
        },
        "confluence_score": confluence["score"],
        "confluence_threshold": confluence["threshold"],
        "confluence_breakdown": confluence["components"],
        "volatility_regime": confluence["components"]["volatility_regime"],
        "status": "calculated_scenario",
        "note": "Historical structure-based scenario; not an order or a prediction.",
    }


def analyze_smc(
    ohlcv: Any,
    *,
    symbol: str,
    timeframe: str,
    swing_window: int = 3,
    equal_tolerance_pct: float = 0.001,
    order_book: dict | None = None,
    higher_timeframe_ohlcv: dict[str, Any] | None = None,
    volatility_ohlcv_15m: Any | None = None,
) -> dict[str, Any]:
    """Return confirmed structure, active zones, liquidity, and structural risk.

    ``ohlcv`` accepts pandas OHLCV DataFrames or CCXT
    ``[timestamp, open, high, low, close, volume]`` rows.
    """
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be a non-empty string.")
    if not isinstance(timeframe, str) or not timeframe.strip():
        raise ValueError("timeframe must be a non-empty string.")
    if isinstance(swing_window, bool) or not isinstance(swing_window, int) or swing_window < 1:
        raise ValueError("swing_window must be a positive integer.")
    if (
        isinstance(equal_tolerance_pct, bool)
        or not isinstance(equal_tolerance_pct, (int, float))
        or not math.isfinite(equal_tolerance_pct)
        or not 0 <= equal_tolerance_pct <= 0.02
    ):
        raise ValueError("equal_tolerance_pct must be between 0 and 0.02.")
    frame = normalize_ohlcv(ohlcv)
    timeframe_minutes = _timeframe_minutes(timeframe)
    requires_higher_timeframes = timeframe_minutes is not None and timeframe_minutes <= 15
    higher_frames: dict[str, Any] = {}
    if isinstance(higher_timeframe_ohlcv, dict):
        for higher_timeframe in ("1h", "4h"):
            source = higher_timeframe_ohlcv.get(higher_timeframe)
            if source is not None:
                higher_frames[higher_timeframe] = normalize_ohlcv(source)
    if timeframe.strip().lower() == "1h":
        higher_frames["1h"] = frame

    events, bias, swing_highs, swing_lows = _structure_events(frame, swing_window)
    atr = _atr14(frame)
    stop_atr = atr
    if timeframe_minutes is not None and timeframe_minutes < 15:
        stop_atr = (
            _atr14(normalize_ohlcv(volatility_ohlcv_15m))
            if volatility_ohlcv_15m is not None
            else 0.0
        )
    order_blocks = _order_blocks(frame, events, atr)
    gaps = _fair_value_gaps(frame)
    pools, sweeps = _liquidity_pools_and_sweeps(
        frame, swing_highs, swing_lows, float(equal_tolerance_pct),
    )
    order_flow = _order_flow_summary(frame, order_book)
    volatility = _volatility_summary(frame)
    confluence = _confluence(bias, order_flow, volatility)
    alignment = (
        _higher_timeframe_alignment(bias, higher_frames, swing_window)
        if requires_higher_timeframes
        else {
            "required": False,
            "aligned": True,
            "entry_direction": bias,
            "biases": {},
            "reason": None,
        }
    )
    if timeframe_minutes is not None and timeframe_minutes < 15 and stop_atr <= 0:
        alignment = {
            **alignment,
            "aligned": False,
            "reason": (
                "No high-probability setup (HTF conflict): a valid 15m ATR "
                "is required to size the volatility buffer."
            ),
        }
    plan = (
        _trade_plan(
            frame,
            bias,
            order_blocks,
            gaps,
            stop_atr,
            confluence,
            hourly_frame=higher_frames.get("1h"),
        )
        if alignment["aligned"]
        else None
    )

    return {
        "source": "CCXT OHLCV / local pandas SMC analysis",
        "symbol": symbol.strip().upper(),
        "timeframe": timeframe,
        "last_close": _finite(frame["close"].iloc[-1]),
        "atr_14": atr,
        "risk_atr": stop_atr,
        "risk_atr_timeframe": (
            "15m"
            if timeframe_minutes is not None and timeframe_minutes < 15
            else timeframe.strip().lower()
        ),
        "order_flow": order_flow,
        "volatility": volatility,
        "confluence": confluence,
        "higher_timeframe_alignment": alignment,
        "market_structure": {
            "bias": bias,
            "events": events[-30:],
            "swing_highs": swing_highs[-30:],
            "swing_lows": swing_lows[-30:],
        },
        "order_blocks": order_blocks[-30:],
        "unmitigated_order_blocks": [
            item for item in order_blocks if item["unmitigated"]
        ][-30:],
        "fair_value_gaps": gaps[-50:],
        "unmitigated_fair_value_gaps": [
            item for item in gaps if item["unmitigated"]
        ][-50:],
        "liquidity_pools": pools[-30:],
        "liquidity_sweeps": sweeps[-30:],
        "trade_scenario": plan,
    }


def fetch_smc_market_data(
    client: Any,
    *,
    symbol: str,
    timeframe: str,
    limit: int = 200,
    order_book_limit: int = 20,
) -> dict[str, Any]:
    """Fetch candles and depth through the resilient public-market-data client.

    The client owns timeout, retry/backoff, and fallback-exchange behavior.
    Exchange labels are sampled after each request because fallback may be
    activated between the candle and order-book fetches.
    """
    candles = client.fetch_ohlcv(
        symbol,
        timeframe=timeframe,
        limit=limit,
    )
    candle_metadata = dict(getattr(client, "last_fetch_metadata", {}) or {})
    order_book = client.fetch_order_book(symbol, limit=order_book_limit)
    order_book_metadata = dict(getattr(client, "last_fetch_metadata", {}) or {})
    return {
        "candles": candles,
        "order_book": order_book,
        "sources": {
            "candles": candle_metadata,
            "order_book": order_book_metadata,
        },
    }


__all__ = ["analyze_smc", "fetch_smc_market_data"]
