"""Coordinate transforms shared by accessibility and screenshot interaction."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


def rectangle(value: Any) -> tuple[float, float, float, float] | None:
    """Return a rectangle as left, top, width, height."""
    if isinstance(value, Mapping):
        normalized = {
            str(key).casefold().replace("_", "").replace(" ", ""): item
            for key, item in value.items()
        }
        if all(key in normalized for key in ("x", "y", "width", "height")):
            x, y = normalized["x"], normalized["y"]
            width, height = normalized["width"], normalized["height"]
        elif all(key in normalized for key in ("x", "y", "w", "h")):
            x, y = normalized["x"], normalized["y"]
            width, height = normalized["w"], normalized["h"]
        elif all(key in normalized for key in ("left", "top", "right", "bottom")):
            x, y = normalized["left"], normalized["top"]
            width = normalized["right"] - x
            height = normalized["bottom"] - y
        else:
            return None
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)) and len(value) == 4:
        x, y, width, height = value
    else:
        return None
    values = (x, y, width, height)
    if any(
        isinstance(item, bool) or not isinstance(item, (int, float))
        for item in values
    ):
        return None
    if width <= 0 or height <= 0:
        return None
    return float(x), float(y), float(width), float(height)


def normalize_uia_rect(
    value: Any,
    *,
    source_window: Any = None,
    target_window: Any = None,
    screen_size: tuple[int, int] | None = None,
) -> dict[str, int] | None:
    """Map UIA bounds into screenshot/click pixels and clamp to that frame.

    UIA and Win32 may report different coordinate spaces under Windows DPI
    scaling. Mapping UIA coordinates relative to the UIA root bounds onto the
    foreground Win32 window rectangle normalizes both the origin and scale.
    """
    rect = rectangle(value)
    if rect is None:
        return None
    x, y, width, height = rect
    source = rectangle(source_window)
    target = rectangle(target_window)
    if source and target:
        source_x, source_y, source_width, source_height = source
        target_x, target_y, target_width, target_height = target
        x = target_x + (x - source_x) * target_width / source_width
        y = target_y + (y - source_y) * target_height / source_height
        width *= target_width / source_width
        height *= target_height / source_height

    left = round(x)
    top = round(y)
    right = round(x + width)
    bottom = round(y + height)
    if screen_size is not None:
        screen_width, screen_height = screen_size
        if screen_width <= 0 or screen_height <= 0:
            return None
        left = min(max(left, 0), screen_width)
        top = min(max(top, 0), screen_height)
        right = min(max(right, 0), screen_width)
        bottom = min(max(bottom, 0), screen_height)
    if right <= left or bottom <= top:
        return None
    return {"x": left, "y": top, "w": right - left, "h": bottom - top}


def normalize_screen_point(
    x: float,
    y: float,
    *,
    source_size: tuple[int, int],
    target_size: tuple[int, int],
) -> tuple[int, int] | None:
    """Scale screenshot-space points into click-space pixels and clamp them."""
    source_width, source_height = source_size
    target_width, target_height = target_size
    if source_width <= 0 or source_height <= 0 or target_width <= 0 or target_height <= 0:
        return None
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in (x, y)):
        return None
    mapped_x = round(float(x) * target_width / source_width)
    mapped_y = round(float(y) * target_height / source_height)
    return (
        min(max(mapped_x, 0), target_width - 1),
        min(max(mapped_y, 0), target_height - 1),
    )
