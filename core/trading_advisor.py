"""Rule-based, read-only trade advisory using quantitative market inputs."""

from __future__ import annotations

import math
from typing import Any

from core.trading_analytics import (
    AnalyticsError,
    calculate_indicators,
    calculate_trade_setup,
)

MIN_CONFLUENCE_SCORE = 75.0
MIN_SCALP_CONFLUENCE_SCORE = 70.0
NO_TRADE_MESSAGE = "No trade setup met; market is chopping, remain in cash."
NO_HIGH_PROBABILITY_SETUP_MESSAGE = "No high-probability setup (HTF conflict)"
PILLAR_WEIGHTS = {
    "trend_alignment": 0.30,
    "momentum_oscillators": 0.30,
    "volume_order_book": 0.40,
}


def _last_two(series: Any) -> tuple[float, float] | None:
    finite = []
    for value in series.tolist():
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            finite.append(number)
    if len(finite) < 2:
        return None
    return finite[-2], finite[-1]


def _score_trend(indicators: Any, direction: str) -> tuple[float, list[str]]:
    checks = []
    aligned = []
    for timeframe, frame in indicators.items():
        ema = _last_two(frame["ema_20"])
        ema_slow = _last_two(frame["ema_50"])
        sma = _last_two(frame["sma_20"])
        sma_slow = _last_two(frame["sma_50"])
        if None in (ema, ema_slow, sma, sma_slow):
            raise AnalyticsError(f"Insufficient moving-average values for {timeframe}.")
        ema_bullish = ema[1] > ema_slow[1]
        ema_bearish = ema[1] < ema_slow[1]
        sma_bullish = sma[1] > sma_slow[1]
        sma_bearish = sma[1] < sma_slow[1]
        checks.extend((
            (f"{timeframe} EMA alignment", ema_bullish if direction == "long" else ema_bearish),
            (f"{timeframe} SMA alignment", sma_bullish if direction == "long" else sma_bearish),
        ))
        aligned_direction = "bullish" if ema_bullish and sma_bullish else (
            "bearish" if ema_bearish and sma_bearish else "mixed"
        )
        aligned.append(
            f"{timeframe}: {aligned_direction}"
        )
    score = 100.0 * sum(ok for _, ok in checks) / len(checks)
    return score, aligned


def _timeframe_trend_bias(frame: Any) -> str:
    ema = _last_two(frame["ema_20"])
    ema_slow = _last_two(frame["ema_50"])
    sma = _last_two(frame["sma_20"])
    sma_slow = _last_two(frame["sma_50"])
    if None in (ema, ema_slow, sma, sma_slow):
        return "mixed"
    if ema[1] > ema_slow[1] and sma[1] > sma_slow[1]:
        return "bullish"
    if ema[1] < ema_slow[1] and sma[1] < sma_slow[1]:
        return "bearish"
    return "mixed"


def _higher_timeframe_bias(indicators: dict[str, Any]) -> str:
    higher = [_timeframe_trend_bias(indicators[name]) for name in ("1h", "4h")]
    if higher[0] == higher[1] and higher[0] in {"bullish", "bearish"}:
        return higher[0]
    return "mixed"


def _rsi_score(value: float, direction: str) -> float:
    if direction == "long":
        if 50 <= value <= 65:
            return 100.0
        if 40 <= value < 50:
            return (value - 40) * 10
        if 65 < value <= 75:
            return (75 - value) * 10
        return 0.0
    if 35 <= value <= 50:
        return 100.0
    if 50 < value <= 60:
        return (60 - value) * 10
    if 25 <= value < 35:
        return (value - 25) * 100 / 10
    return 0.0


def _score_momentum(indicators: Any, direction: str) -> tuple[float, dict[str, Any]]:
    scores = []
    detail = {}
    for timeframe, frame in indicators.items():
        rsi = _last_two(frame["rsi_14"])
        histogram = _last_two(frame["macd_histogram"])
        if rsi is None or histogram is None:
            raise AnalyticsError(f"Insufficient momentum values for {timeframe}.")

        rsi_value = rsi[1]
        rsi_score = _rsi_score(rsi_value, direction)
        sign = 1 if direction == "long" else -1
        current = sign * histogram[1]
        previous = sign * histogram[0]
        if current > 0 and current > previous:
            macd_score = 100.0
        elif current > 0:
            macd_score = 50.0
        else:
            macd_score = 0.0
        scores.extend((rsi_score, macd_score))
        detail[timeframe] = {
            "rsi_14": rsi_value,
            "rsi_score": rsi_score,
            "macd_histogram": histogram[1],
            "macd_histogram_expanding_in_direction": current > 0 and current > previous,
            "macd_histogram_aligned_with_direction": current > 0,
            "macd_score": macd_score,
        }
    return sum(scores) / len(scores), detail


def _order_book_metrics(order_book: dict[str, Any]) -> dict[str, float]:
    if not isinstance(order_book, dict):
        raise ValueError("order_book must be a mapping with bids and asks.")
    bids, asks = order_book.get("bids"), order_book.get("asks")
    if not isinstance(bids, list) or not bids or not isinstance(asks, list) or not asks:
        raise ValueError("order_book must contain non-empty bids and asks.")

    def depth(levels: list[Any]) -> float:
        total = 0.0
        for level in levels[:10]:
            if not isinstance(level, (list, tuple)) or len(level) < 2:
                raise ValueError("order book levels must contain price and amount.")
            price, amount = float(level[0]), float(level[1])
            if not math.isfinite(price) or not math.isfinite(amount) or price <= 0 or amount < 0:
                raise ValueError("order book prices and amounts must be finite and valid.")
            total += price * amount
        return total

    bid_depth, ask_depth = depth(bids), depth(asks)
    best_bid, best_ask = float(bids[0][0]), float(asks[0][0])
    if best_bid <= 0 or best_ask <= 0 or best_ask < best_bid:
        raise ValueError("order book best bid/ask are crossed or invalid.")
    spread_percent = order_book.get("spread_percent")
    if spread_percent is None:
        spread_percent = (best_ask - best_bid) / ((best_ask + best_bid) / 2) * 100
    spread_percent = float(spread_percent)
    if not math.isfinite(spread_percent) or spread_percent < 0:
        raise ValueError("order book spread_percent must be a finite non-negative value.")
    total_depth = bid_depth + ask_depth
    imbalance = (bid_depth - ask_depth) / total_depth if total_depth else 0.0
    return {
        "bid_depth_notional": bid_depth,
        "ask_depth_notional": ask_depth,
        "depth_imbalance": imbalance,
        "spread_percent": spread_percent,
    }


def _score_volume_depth(
    short_term_indicators: Any,
    order_metrics: dict[str, float],
    direction: str,
) -> tuple[float, dict[str, Any]]:
    volume = _last_two(short_term_indicators["volume"])
    if volume is None:
        raise AnalyticsError("Insufficient volume history for the 15m timeframe.")
    history = short_term_indicators["volume"].iloc[:-1].tail(20)
    average_volume = float(history.mean()) if len(history) else 0.0
    volume_ratio = volume[1] / average_volume if average_volume > 0 else 0.0
    # Reward activity above the recent baseline, saturating at a 1.5x spike.
    volume_score = min(100.0, max(0.0, (volume_ratio - 1.0) / 0.5 * 100.0))

    directional_imbalance = (
        order_metrics["depth_imbalance"]
        if direction == "long"
        else -order_metrics["depth_imbalance"]
    )
    depth_score = min(100.0, max(0.0, (directional_imbalance + 0.10) / 0.50 * 100.0))
    spread_score = min(100.0, max(0.0, (0.50 - order_metrics["spread_percent"]) / 0.40 * 100.0))
    combined = volume_score * 0.40 + depth_score * 0.45 + spread_score * 0.15
    return combined, {
        "volume_ratio_vs_prior_20": volume_ratio,
        "volume_spike_score": volume_score,
        **order_metrics,
        "directional_depth_score": depth_score,
        "spread_quality_score": spread_score,
    }


def _evaluate_direction(
    indicators: dict[str, Any],
    order_metrics: dict[str, float],
    direction: str,
) -> dict[str, Any]:
    trend_score, trend_detail = _score_trend(indicators, direction)
    momentum_score, momentum_detail = _score_momentum(indicators, direction)
    volume_score, volume_detail = _score_volume_depth(
        indicators["15m"], order_metrics, direction,
    )
    breakdown = {
        "trend_alignment": {
            "score": trend_score,
            "weight": PILLAR_WEIGHTS["trend_alignment"],
            "timeframes": trend_detail,
        },
        "momentum_oscillators": {
            "score": momentum_score,
            "weight": PILLAR_WEIGHTS["momentum_oscillators"],
            "timeframes": momentum_detail,
        },
        "volume_order_book": {
            "score": volume_score,
            "weight": PILLAR_WEIGHTS["volume_order_book"],
            "metrics": volume_detail,
        },
    }
    total = sum(
        pillar["score"] * pillar["weight"]
        for pillar in breakdown.values()
    )
    return {
        "direction": direction,
        "score": round(total, 2),
        "breakdown": breakdown,
        "directional_confirmation": (
            trend_score == 100.0
            and all(
                item["macd_histogram_aligned_with_direction"]
                and item["rsi_score"] > 0
                for item in momentum_detail.values()
            )
        ),
    }


def _market_bias(candidates: list[dict[str, Any]]) -> str:
    if candidates[0]["score"] == candidates[1]["score"]:
        return "mixed"
    candidate = max(candidates, key=lambda item: item["score"])
    if not candidate["directional_confirmation"]:
        return "mixed"
    return "bullish" if candidate["direction"] == "long" else "bearish"


def _evaluation_card(
    *,
    symbol: str,
    candidates: list[dict[str, Any]],
    score: float | None,
    reason: str | None,
    risk_parameters: dict[str, Any] | None = None,
    indicators: dict[str, Any] | None = None,
) -> dict[str, Any]:
    bias = _market_bias(candidates)
    selected = (
        max(candidates, key=lambda item: item["score"])
        if candidates[0]["score"] != candidates[1]["score"]
        else None
    )
    trend_ok = bool(
        selected
        and _timeframe_trend_bias(indicators["15m"])
        == ("bullish" if selected["direction"] == "long" else "bearish")
    )
    momentum_ok = bool(selected and selected["directional_confirmation"])
    validation_checks = [
        {
            "check": "1h and 4h EMA/SMA alignment with trade direction",
            "passed": bool(
                selected
                and _higher_timeframe_bias(indicators or {}) == (
                    "bullish" if selected["direction"] == "long" else "bearish"
                )
            ),
        },
        {
            "check": "15m execution-timeframe EMA/SMA alignment",
            "passed": trend_ok,
        },
        {
            "check": "RSI and MACD directional agreement across timeframes",
            "passed": momentum_ok,
        },
        {
            "check": "Confluence threshold",
            "passed": score is not None and score >= MIN_CONFLUENCE_SCORE,
        },
        {
            "check": "No conflicting directional scores",
            "passed": selected is not None and bias != "mixed",
        },
        {
            "check": "ATR-based risk parameters available",
            "passed": risk_parameters is not None,
        },
    ]
    return {
        "symbol": symbol,
        "market_bias": bias,
        "confluence_score": score,
        "threshold": MIN_CONFLUENCE_SCORE,
        "confluence_breakdown": (
            selected["breakdown"] if selected else {
                "long": candidates[0]["breakdown"],
                "short": candidates[1]["breakdown"],
            }
        ),
        "indicators": {
            timeframe: {
                name: float(frame[name].iloc[-1])
                for name in (
                    "rsi_14", "macd", "macd_signal", "macd_histogram",
                    "bollinger_lower", "bollinger_mid", "bollinger_upper",
                    "atr_14",
                )
                if name in frame.columns and math.isfinite(float(frame[name].iloc[-1]))
            }
            for timeframe, frame in (indicators or {}).items()
        },
        "validation_checks": validation_checks,
        "risk_parameters": risk_parameters,
        "decision": "advisory" if all(check["passed"] for check in validation_checks) else "wait",
        "reason": reason,
        "disclaimer": (
            "Calculated from historical indicators; no order is submitted, and "
            "prices, fees, and execution can differ."
        ),
    }


def _no_trade(
    *,
    symbol: str,
    score: float | None = None,
    breakdown: dict[str, Any] | None = None,
    reason: str | None = None,
    evaluation_card: dict[str, Any] | None = None,
    message: str = NO_TRADE_MESSAGE,
) -> dict[str, Any]:
    return {
        "status": "no_trade",
        "message": message,
        "symbol": symbol,
        "confluence_score": score,
        "threshold": MIN_CONFLUENCE_SCORE,
        "confluence_breakdown": breakdown,
        "reason": reason,
        "trade_advisory_card": None,
        "trade_evaluation_card": evaluation_card,
    }


def build_trade_advisory(
    *,
    symbol: str,
    ohlcv_1h: Any,
    ohlcv_15m: Any,
    ohlcv_4h: Any | None = None,
    order_book: dict[str, Any],
    entry_price: float | None = None,
    account_equity: float | None = None,
    risk_fraction: float = 0.01,
    precomputed_indicators: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Score market confluence and return a card only at the fixed 75% gate.

    Position quantity is calculated only when the caller supplies account
    equity. No orders are ever submitted by this advisory module.
    """
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be a non-empty string.")
    if account_equity is not None and (
        isinstance(account_equity, bool)
        or not isinstance(account_equity, (int, float))
        or not math.isfinite(account_equity)
        or account_equity <= 0
    ):
        raise ValueError("account_equity must be a positive finite number.")
    if (
        isinstance(risk_fraction, bool)
        or not isinstance(risk_fraction, (int, float))
        or not math.isfinite(risk_fraction)
        or not 0 < risk_fraction <= 1
    ):
        raise ValueError("risk_fraction must be greater than 0 and at most 1.")

    if precomputed_indicators is None:
        if ohlcv_4h is None:
            return _no_trade(
                symbol=symbol.strip().upper(),
                reason=NO_HIGH_PROBABILITY_SETUP_MESSAGE,
                message=NO_HIGH_PROBABILITY_SETUP_MESSAGE,
                evaluation_card={
                    "symbol": symbol.strip().upper(),
                    "market_bias": "mixed",
                    "confluence_score": None,
                    "threshold": MIN_CONFLUENCE_SCORE,
                    "confluence_breakdown": {},
                    "indicators": {},
                    "validation_checks": [
                        {
                            "check": "1h and 4h trend alignment available",
                            "passed": False,
                        }
                    ],
                    "risk_parameters": None,
                    "decision": "wait",
                    "reason": NO_HIGH_PROBABILITY_SETUP_MESSAGE,
                },
            )
        indicators = {
            "1h": calculate_indicators(ohlcv_1h),
            "4h": calculate_indicators(ohlcv_4h),
            "15m": calculate_indicators(ohlcv_15m),
        }
    else:
        if not isinstance(precomputed_indicators, dict) or set(precomputed_indicators) != {
            "1h", "4h", "15m",
        }:
            raise ValueError(
                "precomputed_indicators must contain exactly '1h', '4h', and '15m'."
            )
        indicators = precomputed_indicators
        required_columns = {
            "close", "volume", "ema_20", "ema_50", "sma_20", "sma_50",
            "rsi_14", "macd_histogram", "atr_14",
        }
        for timeframe, frame in indicators.items():
            if not required_columns.issubset(getattr(frame, "columns", ())):
                raise ValueError(
                    f"Precomputed {timeframe} indicators are missing required columns."
                )
    if entry_price is None:
        price = float(indicators["15m"]["close"].iloc[-1])
    else:
        if (
            isinstance(entry_price, bool)
            or not isinstance(entry_price, (int, float))
            or not math.isfinite(entry_price)
            or entry_price <= 0
        ):
            raise ValueError("entry_price must be a positive finite number.")
        price = float(entry_price)
    if not math.isfinite(price) or price <= 0:
        raise ValueError("entry_price must be a positive finite number.")
    order_metrics = _order_book_metrics(order_book)
    candidates = [
        _evaluate_direction(indicators, order_metrics, direction)
        for direction in ("long", "short")
    ]
    if _higher_timeframe_bias(indicators) == "mixed":
        reason = NO_HIGH_PROBABILITY_SETUP_MESSAGE
        evaluation = _evaluation_card(
            symbol=symbol.strip().upper(),
            candidates=candidates,
            score=max(item["score"] for item in candidates),
            reason=reason,
            indicators=indicators,
        )
        return _no_trade(
            symbol=symbol.strip().upper(),
            score=max(item["score"] for item in candidates),
            breakdown={
                item["direction"]: item["breakdown"] for item in candidates
            },
            reason=reason,
            evaluation_card=evaluation,
            message=NO_HIGH_PROBABILITY_SETUP_MESSAGE,
        )
    if candidates[0]["score"] == candidates[1]["score"]:
        evaluation = _evaluation_card(
            symbol=symbol.strip().upper(),
            candidates=candidates,
            score=candidates[0]["score"],
            reason="Long and short confluence scores are tied; direction is ambiguous.",
            indicators=indicators,
        )
        return _no_trade(
            symbol=symbol.strip().upper(),
            score=candidates[0]["score"],
            breakdown={
                "long": candidates[0]["breakdown"],
                "short": candidates[1]["breakdown"],
            },
            reason="Long and short confluence scores are tied; direction is ambiguous.",
            evaluation_card=evaluation,
        )
    candidate = max(candidates, key=lambda item: item["score"])
    score = candidate["score"]
    expected_htf_bias = "bullish" if candidate["direction"] == "long" else "bearish"
    if _higher_timeframe_bias(indicators) != expected_htf_bias:
        reason = NO_HIGH_PROBABILITY_SETUP_MESSAGE
        evaluation = _evaluation_card(
            symbol=symbol.strip().upper(),
            candidates=candidates,
            score=score,
            reason=reason,
            indicators=indicators,
        )
        return _no_trade(
            symbol=symbol.strip().upper(),
            score=score,
            breakdown=candidate["breakdown"],
            reason=reason,
            evaluation_card=evaluation,
            message=NO_HIGH_PROBABILITY_SETUP_MESSAGE,
        )
    if not candidate["directional_confirmation"]:
        reason = "Trend, RSI, and MACD do not agree across 1h and 15m; wait for confirmation."
        evaluation = _evaluation_card(
            symbol=symbol.strip().upper(),
            candidates=candidates,
            score=score,
            reason=reason,
            indicators=indicators,
        )
        return _no_trade(
            symbol=symbol.strip().upper(),
            score=score,
            breakdown=candidate["breakdown"],
            reason=reason,
            evaluation_card=evaluation,
        )
    if score < MIN_CONFLUENCE_SCORE:
        evaluation = _evaluation_card(
            symbol=symbol.strip().upper(),
            candidates=candidates,
            score=score,
            reason=NO_TRADE_MESSAGE,
            indicators=indicators,
        )
        return _no_trade(
            symbol=symbol.strip().upper(),
            score=score,
            breakdown=candidate["breakdown"],
            evaluation_card=evaluation,
        )

    atr = _last_two(indicators["15m"]["atr_14"])
    if atr is None or atr[1] <= 0:
        reason = "A valid positive 15m ATR is required for risk management."
        evaluation = _evaluation_card(
            symbol=symbol.strip().upper(),
            candidates=candidates,
            score=score,
            reason=reason,
            indicators=indicators,
        )
        return _no_trade(
            symbol=symbol.strip().upper(),
            score=score,
            breakdown=candidate["breakdown"],
            reason=reason,
            evaluation_card=evaluation,
        )
    setup = calculate_trade_setup(price, candidate["direction"], atr[1])
    stop_distance = setup["risk_per_unit"]
    target_distance = setup["reward_per_unit_target_1"]
    risk_parameters = {
        "entry_price": setup["recommended_entry_price"],
        "entry_condition": setup["entry_condition"],
        "atr_15m": setup["atr_value"],
        "stop_loss": setup["stop_loss"],
        "profit_target_1": setup["profit_target_1"],
        "profit_target_2": setup["profit_target_2"],
        "risk_reward_target_1": setup["risk_reward_target_1"],
        "risk_reward_target_2": setup["risk_reward_target_2"],
    }
    evaluation = _evaluation_card(
        symbol=symbol.strip().upper(),
        candidates=candidates,
        score=score,
        reason=None,
        risk_parameters=risk_parameters,
        indicators=indicators,
    )
    card = {
        "symbol": symbol.strip().upper(),
        "direction": candidate["direction"],
        "entry_zone": {"low": price, "high": price},
        "entry_price": price,
        "entry_condition": setup["entry_condition"],
        "stop_loss": setup["stop_loss"],
        "take_profit": setup["profit_target_1"],
        "profit_target_1": setup["profit_target_1"],
        "profit_target_2": setup["profit_target_2"],
        "risk_per_unit": stop_distance,
        "reward_per_unit": target_distance,
        "risk_reward_ratio": setup["risk_reward_target_1"],
        "risk_reward_target_2": setup["risk_reward_target_2"],
        "atr_15m": atr[1],
        "confluence_score": score,
        "confluence_breakdown": candidate["breakdown"],
        "market_bias": evaluation["market_bias"],
        "validation_checks": evaluation["validation_checks"],
        "risk_budget": (
            account_equity * risk_fraction if account_equity is not None else None
        ),
        "position_size_units": (
            account_equity * risk_fraction / stop_distance
            if account_equity is not None else None
        ),
        "risk_fraction": risk_fraction if account_equity is not None else None,
        "disclaimer": (
            "Rule-based price scenario; no order is submitted, and execution "
            "prices and liquidity can change."
        ),
    }
    return {
        "status": "advisory",
        "message": "Confluence threshold met; review the trade advisory card.",
        "symbol": symbol.strip().upper(),
        "confluence_score": score,
        "threshold": MIN_CONFLUENCE_SCORE,
        "confluence_breakdown": candidate["breakdown"],
        "trade_advisory_card": card,
        "trade_evaluation_card": evaluation,
    }


def build_live_trade_advisory(
    client: Any,
    *,
    symbol: str,
    account_equity: float | None = None,
    risk_fraction: float = 0.01,
    order_book_limit: int = 100,
) -> dict[str, Any]:
    """Fetch 4h/1h/15m candles and public depth, then evaluate the fixed gate."""
    candles_1h = client.fetch_ohlcv(symbol, timeframe="1h", limit=200)
    candles_4h = client.fetch_ohlcv(symbol, timeframe="4h", limit=200)
    candles_15m = client.fetch_ohlcv(symbol, timeframe="15m", limit=200)
    order_book = client.fetch_order_book(symbol, limit=order_book_limit)
    return build_trade_advisory(
        symbol=symbol,
        ohlcv_1h=candles_1h,
        ohlcv_4h=candles_4h,
        ohlcv_15m=candles_15m,
        order_book=order_book,
        account_equity=account_equity,
        risk_fraction=risk_fraction,
    )


def _scalp_no_trade(
    symbol: str,
    reason: str,
    *,
    score: float | None,
    bias: str,
    direction: str | None = None,
    htf_aligned: bool = False,
) -> dict[str, Any]:
    card = {
        "symbol": symbol.strip().upper(),
        "mode": "scalp",
        "market_bias": bias,
        "direction": direction,
        "confluence_score": score,
        "confluence_threshold": MIN_SCALP_CONFLUENCE_SCORE,
        "timeframes": ["1m", "15m", "1h", "4h"],
        "confluence_state": "mixed",
        "validation_checks": [
            {"check": "1h and 4h trend alignment", "passed": htf_aligned},
            {
                "check": "Scalp confidence threshold",
                "passed": score is not None and score >= MIN_SCALP_CONFLUENCE_SCORE,
            },
            {"check": "Actionable risk levels", "passed": False},
        ],
        "risk_parameters": None,
        "reason": reason,
    }
    return {
        "status": "no_trade",
        "message": reason,
        "trade_evaluation_card": card,
        "trade_advisory_card": None,
    }


def build_scalp_trade_evaluation(
    *,
    symbol: str,
    ohlcv_1m: Any,
    ohlcv_15m: Any,
    ohlcv_1h: Any | None = None,
    ohlcv_4h: Any | None = None,
    profit_target_usd: float | None = None,
) -> dict[str, Any]:
    """Build an explicit 1m/15m scalp scenario with strict 1h/4h alignment.

    Mixed, conflicting, or unavailable higher-timeframe data never produces
    entry, stop, or target levels.
    """
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be a non-empty string.")
    if profit_target_usd is not None and (
        isinstance(profit_target_usd, bool)
        or not isinstance(profit_target_usd, (int, float))
        or not math.isfinite(profit_target_usd)
        or profit_target_usd <= 0
    ):
        raise ValueError("profit_target_usd must be a positive finite number.")

    if ohlcv_1h is None or ohlcv_4h is None:
        return _scalp_no_trade(
            symbol,
            NO_HIGH_PROBABILITY_SETUP_MESSAGE,
            score=None,
            bias="mixed",
        )
    indicators = {
        "1m": calculate_indicators(ohlcv_1m),
        "15m": calculate_indicators(ohlcv_15m),
        "1h": calculate_indicators(ohlcv_1h),
        "4h": calculate_indicators(ohlcv_4h),
    }
    candidates = []
    for direction in ("long", "short"):
        trend_score, trend_detail = _score_trend(indicators, direction)
        momentum_score, momentum_detail = _score_momentum(indicators, direction)
        score = round(trend_score * 0.5 + momentum_score * 0.5, 2)
        candidates.append({
            "direction": direction,
            "score": score,
            "trend_score": trend_score,
            "trend_detail": trend_detail,
            "momentum_score": momentum_score,
            "momentum_detail": momentum_detail,
        })

    candidates.sort(key=lambda candidate: candidate["score"], reverse=True)
    higher_bias = _higher_timeframe_bias(indicators)
    if higher_bias == "mixed":
        return _scalp_no_trade(
            symbol,
            NO_HIGH_PROBABILITY_SETUP_MESSAGE,
            score=max(candidate["score"] for candidate in candidates),
            bias="mixed",
        )
    if candidates[0]["score"] == candidates[1]["score"]:
        # A tie can still have a measurable short-term oscillator direction.
        one_minute = indicators["1m"]
        macd = _last_two(one_minute["macd_histogram"])
        rsi = _last_two(one_minute["rsi_14"])
        if macd and macd[1] > 0 and rsi and rsi[1] > 50:
            direction = "long"
        elif macd and macd[1] < 0 and rsi and rsi[1] < 50:
            direction = "short"
        else:
            return {
                "status": "wait",
                "message": "Scalp evaluation is directionless: 1m/15m signals are flat or tied.",
                "trade_evaluation_card": {
                    "symbol": symbol.strip().upper(),
                    "mode": "scalp",
                    "market_bias": "neutral",
                    "confluence_score": candidates[0]["score"],
                    "timeframes": ["1m", "15m"],
                    "indicators": {
                        timeframe: {
                            name: (
                                float(frame[name].iloc[-1])
                                if math.isfinite(float(frame[name].iloc[-1]))
                                else None
                            )
                            for name in (
                                "close", "rsi_14", "macd_histogram", "atr_14",
                            )
                        }
                        for timeframe, frame in indicators.items()
                    },
                    "validation_checks": [
                        {"check": "Directional agreement", "passed": False},
                        {"check": "Positive 1m ATR", "passed": False},
                    ],
                    "risk_parameters": None,
                    "reason": "No direction is inferred from flat or tied signals.",
                },
                "trade_advisory_card": None,
            }
    else:
        direction = candidates[0]["direction"]

    selected = next(candidate for candidate in candidates if candidate["direction"] == direction)
    htf_bias = higher_bias
    if htf_bias != ("bullish" if direction == "long" else "bearish"):
        return _scalp_no_trade(
            symbol,
            NO_HIGH_PROBABILITY_SETUP_MESSAGE,
            score=selected["score"],
            bias="mixed",
            direction=direction,
        )
    if selected["score"] < MIN_SCALP_CONFLUENCE_SCORE:
        return _scalp_no_trade(
            symbol,
            f"No high-probability setup (confidence below "
            f"{MIN_SCALP_CONFLUENCE_SCORE:.0f}/100)",
            score=selected["score"],
            bias=htf_bias,
            direction=direction,
            htf_aligned=True,
        )
    short_frame = indicators["1m"]
    entry = float(short_frame["close"].iloc[-1])
    atr_values = _last_two(short_frame["atr_14"])
    if atr_values is None or atr_values[1] <= 0:
        raise AnalyticsError("A positive 1m ATR is required for a scalp setup.")
    setup = calculate_trade_setup(entry, direction, atr_values[1])
    trend_aligned = selected["trend_score"] == 100
    momentum_confirmed = all(
        item["macd_histogram_aligned_with_direction"] and item["rsi_score"] > 0
        for item in selected["momentum_detail"].values()
    )
    mixed = not (trend_aligned and momentum_confirmed)
    if mixed:
        return _scalp_no_trade(
            symbol,
            NO_HIGH_PROBABILITY_SETUP_MESSAGE,
            score=selected["score"],
            bias="mixed",
            direction=direction,
            htf_aligned=True,
        )
    risk_parameters = {
        "entry_price": setup["recommended_entry_price"],
        "entry_condition": setup["entry_condition"],
        "atr_1m": setup["atr_value"],
        "stop_loss": setup["stop_loss"],
        "profit_target_1_2r": setup["profit_target_1"],
        "profit_target_2_3r": setup["profit_target_2"],
        "risk_reward_target_1": setup["risk_reward_target_1"],
        "risk_reward_target_2": setup["risk_reward_target_2"],
    }
    target_units = (
        float(profit_target_usd) / setup["reward_per_unit_target_1"]
        if profit_target_usd is not None
        else None
    )
    evaluation = {
        "symbol": symbol.strip().upper(),
        "mode": "scalp",
        "market_bias": "bullish" if direction == "long" else "bearish",
        "direction": direction,
        "confluence_score": selected["score"],
        "confluence_breakdown": {
            "trend_alignment": {
                "score": selected["trend_score"],
                "weight": 0.5,
                "timeframes": selected["trend_detail"],
            },
            "momentum_oscillators": {
                "score": selected["momentum_score"],
                "weight": 0.5,
                "timeframes": selected["momentum_detail"],
            },
        },
        "timeframes": ["1m", "15m"],
        "indicators": {
            timeframe: {
                name: float(frame[name].iloc[-1])
                for name in (
                    "close", "rsi_14", "macd", "macd_signal",
                    "macd_histogram", "atr_14", "ema_20", "ema_50",
                    "bollinger_lower", "bollinger_mid", "bollinger_upper",
                )
                if name in frame.columns
                and math.isfinite(float(frame[name].iloc[-1]))
            }
            for timeframe, frame in indicators.items()
        },
        "validation_checks": [
            {"check": "1m ATR available and positive", "passed": True},
            {"check": "1m/15m trend and momentum fully aligned", "passed": not mixed},
            {"check": "Both directional candidates evaluated", "passed": True},
        ],
        "risk_parameters": risk_parameters,
        "confluence_state": "mixed" if mixed else "aligned",
        "reason": (
            "Best available directional scalp scenario; signals are mixed, so "
            "the displayed side has lower confluence."
            if mixed
            else "1m and 15m directional checks align."
        ),
        "requested_profit_target_usd": (
            float(profit_target_usd) if profit_target_usd is not None else None
        ),
        "units_for_target_1_profit": target_units,
        "risk_at_suggested_units_usd": (
            target_units * setup["risk_per_unit"] if target_units is not None else None
        ),
        "scenario_note": (
            "Calculated price scenario, not an outcome guarantee. The requested "
            "dollar target assumes the reported unit quantity and excludes fees, "
            "slippage, and funding."
        ),
    }
    return {
        "status": "scalp_scenario",
        "message": "Calculated 1m/15m scalp scenario; review its confluence and risk values.",
        "trade_evaluation_card": evaluation,
        "trade_advisory_card": {
            "symbol": symbol.strip().upper(),
            "direction": direction,
            "entry_price": setup["recommended_entry_price"],
            "stop_loss": setup["stop_loss"],
            "profit_target_1": setup["profit_target_1"],
            "profit_target_2": setup["profit_target_2"],
            "risk_reward_target_1": 2.0,
            "risk_reward_target_2": 3.0,
            "confluence_score": selected["score"],
            "confluence_state": evaluation["confluence_state"],
            "units_for_target_1_profit": target_units,
            "risk_at_suggested_units_usd": evaluation["risk_at_suggested_units_usd"],
        },
    }
