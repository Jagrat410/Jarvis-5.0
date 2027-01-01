"""Local chart-image geometry extraction without sending screenshots elsewhere."""

from __future__ import annotations

import io
import math
import os
import re
import shutil
from pathlib import Path
from typing import Any


class VisionAnalysisError(ValueError):
    """Raised when an image cannot be decoded or has no usable chart pixels."""


def _load_image(source: Any):
    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise RuntimeError("Chart image analysis requires opencv-python and numpy.") from exc

    if isinstance(source, (str, os.PathLike, Path)):
        image = cv2.imread(os.fspath(source), cv2.IMREAD_COLOR)
    elif isinstance(source, (bytes, bytearray, memoryview)):
        image = cv2.imdecode(
            np.frombuffer(source, dtype=np.uint8),
            cv2.IMREAD_COLOR,
        )
    elif hasattr(source, "convert"):
        buffer = io.BytesIO()
        source.convert("RGB").save(buffer, format="PNG")
        image = cv2.imdecode(
            np.frombuffer(buffer.getvalue(), dtype=np.uint8),
            cv2.IMREAD_COLOR,
        )
    else:
        raise VisionAnalysisError(
            "source must be an image path, encoded image bytes, or PIL image."
        )
    if image is None or image.ndim != 3 or image.shape[0] < 20 or image.shape[1] < 20:
        raise VisionAnalysisError("Image could not be decoded or is too small.")
    return image, cv2, np


def _ocr_price_labels(image: Any, data_bounds: dict[str, int]) -> list[dict[str, Any]]:
    if not shutil.which("tesseract"):
        return []
    try:
        import pytesseract
        from pytesseract import Output
    except ImportError:
        return []

    left = max(0, int(image.shape[1] * 0.78))
    right = image.shape[1]
    top = data_bounds["top"]
    bottom = data_bounds["bottom"]
    crop = image[top:bottom + 1, left:right]
    if crop.size == 0:
        return []
    data = pytesseract.image_to_data(
        crop,
        output_type=Output.DICT,
        config="--psm 6 -c tessedit_char_whitelist=0123456789.,$",
    )
    labels = []
    for index, raw_text in enumerate(data.get("text", [])):
        text = str(raw_text).strip().replace(",", "")
        if not re.fullmatch(r"\$?\d+(?:\.\d+)?", text):
            continue
        try:
            confidence = float(data.get("conf", [0] * len(data["text"]))[index])
        except (TypeError, ValueError):
            continue
        if confidence < 50:
            continue
        try:
            price = float(text.removeprefix("$"))
        except ValueError:
            continue
        if not math.isfinite(price) or price <= 0:
            continue
        y = top + int(data["top"][index]) + int(data["height"][index]) // 2
        labels.append({"price": price, "y_px": y, "text": text})
    return labels


def analyze_chart_image(source: Any) -> dict[str, Any]:
    """Extract colored candle geometry, pixel swings, and OCR-backed price levels.

    Price values are only mapped to pixels when at least two distinct price
    labels can be read from the chart's right-hand scale. Otherwise the result
    reports pixel coordinates without guessing numeric prices.
    """
    image, cv2, np = _load_image(source)
    height, width = image.shape[:2]
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    red = (
        cv2.inRange(hsv, np.array([0, 65, 45]), np.array([12, 255, 255]))
        | cv2.inRange(hsv, np.array([168, 65, 45]), np.array([180, 255, 255]))
    )
    green = cv2.inRange(
        hsv,
        np.array([30, 45, 35]),
        np.array([100, 255, 255]),
    )
    candle_mask = red | green
    row_limit = int(height * 0.92)
    candle_mask[row_limit:, :] = 0
    active_columns = np.flatnonzero(candle_mask.any(axis=0))
    if len(active_columns) < 3:
        raise VisionAnalysisError(
            "No sufficiently clear red/green candle marks were detected."
        )

    groups = []
    start = previous = int(active_columns[0])
    for value in active_columns[1:]:
        value = int(value)
        if value - previous > 2:
            groups.append((start, previous))
            start = value
        previous = value
    groups.append((start, previous))

    candles = []
    for x_start, x_end in groups:
        if x_end - x_start + 1 > max(18, int(width * 0.025)):
            continue
        region = candle_mask[:, x_start:x_end + 1]
        ys, xs = np.where(region > 0)
        if len(ys) < 2:
            continue
        center_x = int((x_start + x_end) / 2)
        color_region = green[:, x_start:x_end + 1]
        bullish = int(np.count_nonzero(color_region)) >= len(ys) / 2
        candles.append({
            "x_px": center_x,
            "high_y_px": int(ys.min()),
            "low_y_px": int(ys.max()),
            "direction": "bullish" if bullish else "bearish",
        })
    if len(candles) < 3:
        raise VisionAnalysisError("Too few distinct candle bodies were detected.")

    candles.sort(key=lambda candle: candle["x_px"])
    data_bounds = {
        "left": min(item["x_px"] for item in candles),
        "top": min(item["high_y_px"] for item in candles),
        "right": max(item["x_px"] for item in candles),
        "bottom": max(item["low_y_px"] for item in candles),
    }
    swing_highs = []
    swing_lows = []
    for index in range(1, len(candles) - 1):
        previous, current, following = candles[index - 1:index + 2]
        if current["high_y_px"] < previous["high_y_px"] and current["high_y_px"] < following["high_y_px"]:
            swing_highs.append({
                "x_px": current["x_px"],
                "y_px": current["high_y_px"],
            })
        if current["low_y_px"] > previous["low_y_px"] and current["low_y_px"] > following["low_y_px"]:
            swing_lows.append({
                "x_px": current["x_px"],
                "y_px": current["low_y_px"],
            })

    price_labels = _ocr_price_labels(image, data_bounds)
    distinct_y = {item["y_px"] for item in price_labels}
    price_mapping = None
    if len(distinct_y) >= 2:
        top_label = min(price_labels, key=lambda item: item["y_px"])
        bottom_label = max(price_labels, key=lambda item: item["y_px"])
        if top_label["y_px"] != bottom_label["y_px"]:
            slope = (
                bottom_label["price"] - top_label["price"]
            ) / (bottom_label["y_px"] - top_label["y_px"])

            def map_swing(point: dict[str, int]) -> dict[str, Any]:
                return {
                    **point,
                    "price": top_label["price"] + (point["y_px"] - top_label["y_px"]) * slope,
                }

            swing_highs = [map_swing(point) for point in swing_highs]
            swing_lows = [map_swing(point) for point in swing_lows]
            price_mapping = {
                "method": "linear interpolation from OCR labels",
                "top_label": top_label,
                "bottom_label": bottom_label,
            }

    return {
        "source": "local chart image pixels",
        "image_size_px": {"width": width, "height": height},
        "chart_geometry": {
            "data_bounds_px": data_bounds,
            "detected_candle_count": len(candles),
        },
        "candles": candles[-100:],
        "swing_highs": swing_highs[-50:],
        "swing_lows": swing_lows[-50:],
        "price_scale": {
            "labels": price_labels,
            "mapping": price_mapping,
            "numeric_prices_available": price_mapping is not None,
        },
        "limitations": (
            []
            if price_mapping is not None
            else ["No reliable numeric price scale was extracted; swing levels are pixel coordinates only."]
        ),
    }


__all__ = ["VisionAnalysisError", "analyze_chart_image"]
