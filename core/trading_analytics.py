"""Deterministic, local technical analysis and scenario-based risk levels."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any


class AnalyticsError(ValueError):
    """Raised when OHLCV inputs cannot support a reliable indicator report."""


def _dependencies():
    try:
        import pandas as pd
        import pandas_ta_classic as ta
    except ImportError as exc:
        raise RuntimeError(
            "Quantitative analysis dependencies are missing; install "
            "ccxt, pandas, and pandas-ta-classic from requirements.txt."
        ) from exc
    return pd, ta


def normalize_ohlcv(ohlcv: Any):
    """Return a validated copy of OHLCV input as a UTC-indexed DataFrame.

    Accepts a pandas DataFrame with OHLCV columns or CCXT rows in
    ``[timestamp, open, high, low, close, volume]`` form.
    """
    pd, _ = _dependencies()
    if isinstance(ohlcv, pd.DataFrame):
        frame = ohlcv.copy()
        frame.columns = [str(column).casefold() for column in frame.columns]
    elif isinstance(ohlcv, Sequence) and not isinstance(ohlcv, (str, bytes)):
        rows = list(ohlcv)
        if any(not isinstance(row, (list, tuple)) or len(row) < 6 for row in rows):
            raise AnalyticsError("CCXT OHLCV rows must contain timestamp and five values.")
        frame = pd.DataFrame(
            [row[:6] for row in rows],
            columns=["timestamp", "open", "high", "low", "close", "volume"],
        )
    else:
        raise AnalyticsError("ohlcv must be a DataFrame or a sequence of CCXT rows.")

    required = ("open", "high", "low", "close", "volume")
    missing = [column for column in required if column not in frame.columns]
    if missing:
        raise AnalyticsError(f"OHLCV data is missing columns: {', '.join(missing)}.")
    if len(frame) < 52:
        raise AnalyticsError(
            "At least 52 candles are required for the Ichimoku baseline."
        )
    for column in required:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame = frame.dropna(subset=list(required))
    if len(frame) < 52:
        raise AnalyticsError("At least 52 valid OHLCV candles are required.")
    if not all(
        math.isfinite(float(value))
        for value in frame.loc[:, required].to_numpy().ravel()
    ):
        raise AnalyticsError("OHLCV values must be finite numbers.")
    if (frame["volume"] < 0).any():
        raise AnalyticsError("OHLCV volume cannot be negative.")
    if (frame["high"] < frame[["open", "close", "low"]].max(axis=1)).any():
        raise AnalyticsError("Each candle high must be >= open, close, and low.")
    if (frame["low"] > frame[["open", "close", "high"]].min(axis=1)).any():
        raise AnalyticsError("Each candle low must be <= open, close, and high.")

    if "timestamp" in frame.columns:
        timestamps = pd.to_datetime(frame["timestamp"], unit="ms", utc=True, errors="coerce")
        # A caller may provide ISO timestamps or datetime objects instead of
        # CCXT millisecond values.
        if timestamps.isna().any():
            timestamps = pd.to_datetime(frame["timestamp"], utc=True, errors="coerce")
        if timestamps.isna().any():
            raise AnalyticsError("OHLCV timestamps must be valid UTC timestamps.")
        frame.index = timestamps
        frame = frame.drop(columns=["timestamp"])
    elif not isinstance(frame.index, pd.DatetimeIndex):
        frame.index = pd.RangeIndex(start=0, stop=len(frame), step=1)
    if isinstance(frame.index, pd.DatetimeIndex):
        if frame.index.tz is None:
            frame.index = frame.index.tz_localize("UTC")
        else:
            frame.index = frame.index.tz_convert("UTC")
        if frame.index.has_duplicates or not frame.index.is_monotonic_increasing:
            raise AnalyticsError("OHLCV timestamps must be unique and ascending.")
    return frame


def calculate_indicators(ohlcv: Any):
    """Calculate EMA/SMA, RSI, MACD, ATR, Ichimoku, and Williams %R."""
    pd, ta = _dependencies()
    frame = normalize_ohlcv(ohlcv)
    high, low, close = frame["high"], frame["low"], frame["close"]
    indicators = frame.copy()

    calculations = {
        "ema_20": ta.ema(close, length=20, talib=False),
        "ema_50": ta.ema(close, length=50, talib=False),
        "sma_20": ta.sma(close, length=20, talib=False),
        "sma_50": ta.sma(close, length=50, talib=False),
        "rsi_14": ta.rsi(close, length=14, talib=False),
        "atr_14": ta.atr(high, low, close, length=14, talib=False),
        "williams_r_14": ta.willr(high, low, close, length=14, talib=False),
    }
    bollinger = ta.bbands(close, length=20, std=2, talib=False)
    if bollinger is None or bollinger.empty:
        raise AnalyticsError("Bollinger Bands could not be calculated.")
    for output, prefix in (
        ("bollinger_lower", "BBL_"),
        ("bollinger_mid", "BBM_"),
        ("bollinger_upper", "BBU_"),
    ):
        source = next(
            (column for column in bollinger.columns if str(column).startswith(prefix)),
            None,
        )
        if source is None:
            raise AnalyticsError(f"pandas-ta-classic did not return {output}.")
        calculations[output] = bollinger[source]
    macd = ta.macd(close, fast=12, slow=26, signal=9, talib=False)
    if macd is None or macd.empty:
        raise AnalyticsError("MACD could not be calculated from these candles.")
    macd_columns = {
        "macd": next((col for col in macd if str(col).startswith("MACD_")), None),
        "macd_signal": next((col for col in macd if str(col).startswith("MACDs_")), None),
        "macd_histogram": next((col for col in macd if str(col).startswith("MACDh_")), None),
    }
    for output, source in macd_columns.items():
        if source is None:
            raise AnalyticsError(f"pandas-ta-classic did not return {output}.")
        calculations[output] = macd[source]

    ichimoku_result = ta.ichimoku(high, low, close)
    ichimoku = (
        ichimoku_result[0]
        if isinstance(ichimoku_result, tuple)
        else ichimoku_result
    )
    if ichimoku is None or ichimoku.empty:
        raise AnalyticsError("Ichimoku could not be calculated from these candles.")
    ichimoku_columns = {
        "ichimoku_conversion": ("ITS_", "ISA_"),
        "ichimoku_base": ("IKS_", "ISB_"),
        "ichimoku_span_a": ("ISA_",),
        "ichimoku_span_b": ("ISB_",),
    }
    for output, prefixes in ichimoku_columns.items():
        source = next(
            (
                col for col in ichimoku.columns
                if any(str(col).startswith(prefix) for prefix in prefixes)
            ),
            None,
        )
        if source is None:
            raise AnalyticsError(f"pandas-ta-classic did not return {output}.")
        calculations[output] = ichimoku[source]

    for name, values in calculations.items():
        if values is None:
            raise AnalyticsError(f"pandas-ta-classic did not return {name}.")
        if isinstance(values, pd.DataFrame):
            if values.shape[1] != 1:
                raise AnalyticsError(f"Indicator {name} returned multiple columns.")
            values = values.iloc[:, 0]
        indicators[name] = values
    return indicators


def detect_support_resistance(
    prices: Sequence[float],
    *,
    window: int = 3,
    tolerance_pct: float = 0.005,
    max_levels: int = 5,
) -> dict[str, list[float]]:
    """Detect clustered pivot lows and highs from a historical price series.

    Levels are deterministic rolling-window pivots clustered by relative
    distance. They are historical reference levels, not predictive guarantees.
    """
    if isinstance(window, bool) or not isinstance(window, int) or window < 1:
        raise ValueError("window must be a positive integer.")
    if (
        isinstance(tolerance_pct, bool)
        or not isinstance(tolerance_pct, (int, float))
        or not math.isfinite(tolerance_pct)
        or tolerance_pct < 0
    ):
        raise ValueError("tolerance_pct must be a finite non-negative number.")
    if isinstance(max_levels, bool) or not isinstance(max_levels, int) or max_levels < 1:
        raise ValueError("max_levels must be a positive integer.")
    values = [float(price) for price in prices]
    if len(values) < 2 * window + 1:
        raise AnalyticsError("Not enough prices to detect pivot levels.")
    if any(not math.isfinite(price) or price <= 0 for price in values):
        raise AnalyticsError("Historical prices must be finite and positive.")

    pivot_lows, pivot_highs = [], []
    for index in range(window, len(values) - window):
        neighborhood = values[index - window:index + window + 1]
        if values[index] == min(neighborhood):
            pivot_lows.append(values[index])
        if values[index] == max(neighborhood):
            pivot_highs.append(values[index])

    def cluster(pivots: list[float]) -> list[float]:
        clusters: list[list[float]] = []
        for value in pivots:
            group = next(
                (
                    candidate for candidate in clusters
                    if abs(value - sum(candidate) / len(candidate))
                    <= max(value, sum(candidate) / len(candidate)) * tolerance_pct
                ),
                None,
            )
            if group is None:
                clusters.append([value])
            else:
                group.append(value)
        # Repeatedly tested pivots rank above isolated levels.
        ranked = sorted(clusters, key=len, reverse=True)
        return sorted(
            (sum(group) / len(group) for group in ranked[:max_levels])
        )

    return {"support": cluster(pivot_lows), "resistance": cluster(pivot_highs)}


def calculate_fibonacci_levels(prices: Sequence[float]) -> dict[str, float]:
    """Return standard retracement levels across the observed range."""
    values = [float(price) for price in prices]
    if not values or any(not math.isfinite(price) or price <= 0 for price in values):
        raise AnalyticsError("Historical prices must be finite and positive.")
    low, high = min(values), max(values)
    span = high - low
    if span == 0:
        raise AnalyticsError("Fibonacci levels require a non-zero price range.")
    return {
        "0.0%": high,
        "23.6%": high - span * 0.236,
        "38.2%": high - span * 0.382,
        "50.0%": high - span * 0.5,
        "61.8%": high - span * 0.618,
        "78.6%": high - span * 0.786,
        "100.0%": low,
    }


def calculate_trade_setup(
    current_price: float,
    direction: str,
    atr_value: float,
) -> dict[str, Any]:
    """Calculate a deterministic entry and ATR-bounded 2R/3R target plan."""
    for name, value in (("current_price", current_price), ("atr_value", atr_value)):
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
        ):
            raise ValueError(f"{name} must be a positive finite number.")
    if direction not in ("long", "short"):
        raise ValueError("direction must be 'long' or 'short'.")
    entry = float(current_price)
    risk_distance = 1.5 * float(atr_value)
    reward_1, reward_2 = 2.0 * risk_distance, 3.0 * risk_distance
    sign = 1 if direction == "long" else -1
    return {
        "direction": direction,
        "recommended_entry_price": entry,
        "entry_condition": "market_entry_at_current_price",
        "stop_loss": entry - sign * risk_distance,
        "profit_target_1": entry + sign * reward_1,
        "profit_target_2": entry + sign * reward_2,
        "risk_per_unit": risk_distance,
        "reward_per_unit_target_1": reward_1,
        "reward_per_unit_target_2": reward_2,
        "risk_reward_target_1": 2.0,
        "risk_reward_target_2": 3.0,
        "atr_value": float(atr_value),
        "atr_stop_multiple": 1.5,
    }


def _last_finite(series: Any) -> float | None:
    for value in reversed(series.tolist()):
        if value is not None and not (isinstance(value, float) and math.isnan(value)):
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(number):
                return number
    return None


def _momentum_bias(row: dict[str, float | None]) -> str:
    votes = 0
    for fast, slow in (
        (row["ema_20"], row["ema_50"]),
        (row["sma_20"], row["sma_50"]),
        (row["ichimoku_conversion"], row["ichimoku_base"]),
    ):
        if fast is not None and slow is not None:
            votes += 1 if fast > slow else -1 if fast < slow else 0
    if row["macd_histogram"] is not None:
        votes += 1 if row["macd_histogram"] > 0 else -1 if row["macd_histogram"] < 0 else 0
    rsi = row["rsi_14"]
    if rsi is not None:
        votes += 1 if rsi >= 55 else -1 if rsi <= 45 else 0
    return "bullish" if votes >= 2 else "bearish" if votes <= -2 else "neutral"


def build_analysis_report(
    ohlcv: Any,
    *,
    symbol: str,
    timeframe: str,
    entry_price: float | None = None,
    direction: str | None = None,
    risk_reward: float = 2.0,
    atr_stop_multiple: float = 1.5,
) -> dict[str, Any]:
    """Build an indicator report and explicitly hypothetical ATR risk scenarios.

    When direction is omitted, the plan follows the computed momentum bias;
    neutral momentum produces no directional plan. Targets are arithmetic
    scenarios, not a recommendation or a prediction.
    """
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be a non-empty string.")
    if not isinstance(timeframe, str) or not timeframe.strip():
        raise ValueError("timeframe must be a non-empty string.")
    if direction not in (None, "long", "short"):
        raise ValueError("direction must be 'long', 'short', or None.")
    if (
        isinstance(risk_reward, bool)
        or not isinstance(risk_reward, (int, float))
        or not math.isfinite(risk_reward)
        or risk_reward <= 0
    ):
        raise ValueError("risk_reward must be a positive finite number.")
    if (
        isinstance(atr_stop_multiple, bool)
        or not isinstance(atr_stop_multiple, (int, float))
        or not math.isfinite(atr_stop_multiple)
        or atr_stop_multiple <= 0
    ):
        raise ValueError("atr_stop_multiple must be a positive finite number.")

    indicators = calculate_indicators(ohlcv)
    latest = {
        name: _last_finite(indicators[name])
        for name in (
            "ema_20", "ema_50", "sma_20", "sma_50", "rsi_14",
            "macd", "macd_signal", "macd_histogram", "atr_14",
            "bollinger_lower", "bollinger_mid", "bollinger_upper",
            "ichimoku_conversion", "ichimoku_base", "ichimoku_span_a",
            "ichimoku_span_b", "williams_r_14",
        )
    }
    current_price = _last_finite(indicators["close"])
    if current_price is None:
        raise AnalyticsError("Latest close price is unavailable.")
    historical_closes = indicators["close"].astype(float).tolist()
    support_resistance = detect_support_resistance(historical_closes)
    fibonacci = (
        calculate_fibonacci_levels(historical_closes)
        if max(historical_closes) != min(historical_closes)
        else None
    )
    bias = _momentum_bias(latest)
    chosen_direction = direction or (
        "long" if bias == "bullish" else "short" if bias == "bearish" else None
    )
    if entry_price is None:
        entry = current_price
    else:
        if (
            isinstance(entry_price, bool)
            or not isinstance(entry_price, (int, float))
            or not math.isfinite(entry_price)
            or entry_price <= 0
        ):
            raise ValueError("entry_price must be a positive finite number.")
        entry = float(entry_price)
    atr = latest["atr_14"]
    plan = None
    if chosen_direction is not None and atr is not None and atr > 0:
        risk = atr * float(atr_stop_multiple)
        sign = 1 if chosen_direction == "long" else -1
        stop = entry - sign * risk
        target = entry + sign * risk * float(risk_reward)
        plan = {
            "direction": chosen_direction,
            "entry": entry,
            "stop_loss": stop,
            "target": target,
            "risk_per_unit": risk,
            "reward_per_unit": risk * float(risk_reward),
            "risk_reward": float(risk_reward),
            "atr_stop_multiple": float(atr_stop_multiple),
            "based_on": "ATR scenario; informational, not a trading recommendation.",
        }

    timestamp = None
    if hasattr(indicators.index, "to_pydatetime"):
        timestamp = indicators.index[-1].isoformat()
    return {
        "symbol": symbol.strip().upper(),
        "timeframe": timeframe.strip(),
        "timestamp": timestamp,
        "close": current_price,
        "momentum_bias": bias,
        "indicators": latest,
        "support_resistance": support_resistance,
        "fibonacci_levels": fibonacci,
        "risk_plan": plan,
        "disclaimer": (
            "Indicators and ATR-based levels are calculated from historical "
            "market data; they are scenarios, not guaranteed outcomes."
        ),
    }


def build_live_analysis_report(
    client: Any,
    *,
    symbol: str,
    timeframe: str = "1h",
    limit: int = 200,
    **risk_parameters: Any,
) -> dict[str, Any]:
    """Fetch public OHLCV through a market client and analyze it locally."""
    candles = client.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
    return build_analysis_report(
        candles,
        symbol=symbol,
        timeframe=timeframe,
        **risk_parameters,
    )
