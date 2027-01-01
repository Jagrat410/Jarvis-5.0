"""Strict local matcher for a small set of unambiguous computer-control intents."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

_SCROLL = re.compile(
    r"^scroll (down|up|left|right)(?: (a bit|page|a page))?$"
)
_TABS = {
    "next tab": ("ctrl", "tab"),
    "previous tab": ("ctrl", "shift", "tab"),
    "prev tab": ("ctrl", "shift", "tab"),
    "new tab": ("ctrl", "t"),
    "close tab": ("ctrl", "w"),
}
_CONTINUATIONS = {"a little more", "more", "keep scrolling"}
_NOTCHES_PER_PAGE = 6


@dataclass(frozen=True)
class ReflexIntent:
    kind: str
    direction: str | None = None
    amount: int | str | None = None
    pointer: tuple[int, int] | None = None
    shortcut: tuple[str, ...] | None = None


def match_instant_intent(
    text: str,
    *,
    last_scroll: tuple[float, int, int] | None = None,
    now: float | None = None,
) -> ReflexIntent | None:
    """Match only exact local commands; ambiguous or compound text falls through."""
    if not isinstance(text, str) or "\n" in text or "\r" in text:
        return None
    phrase = re.sub(r"\s+", " ", text.strip().casefold())
    if phrase in {"click", "left click", "click here"}:
        return ReflexIntent(kind="click")
    if phrase in _TABS:
        return ReflexIntent(kind="shortcut", shortcut=_TABS[phrase])

    match = _SCROLL.fullmatch(phrase)
    if match:
        qualifier = match.group(2)
        amount: int | str = (
            "page" if qualifier in {"page", "a page"}
            else 1 if qualifier == "a bit"
            else 3
        )
        return ReflexIntent(kind="scroll", direction=match.group(1), amount=amount)

    if phrase in _CONTINUATIONS and last_scroll is not None:
        timestamp, dx, dy = last_scroll
        current = time.monotonic() if now is None else now
        age = current - timestamp
        if not 0 <= age <= 10.0 or not (dx or dy):
            return None
        if abs(dx) >= abs(dy) and dx:
            direction = "right" if dx > 0 else "left"
            previous_amount = abs(dx)
        else:
            direction = "down" if dy > 0 else "up"
            previous_amount = abs(dy)
        amount = max(1, round(previous_amount / 2)) if phrase == "a little more" else previous_amount
        return ReflexIntent(kind="scroll", direction=direction, amount=amount)
    return None


def plan_instant_commands(
    intent: ReflexIntent,
    *,
    width: int,
    height: int,
    cursor: tuple[int, int] | None = None,
) -> list[dict[str, object]]:
    """Return normalized action dictionaries consumed by computer_control.py."""
    if width <= 0 or height <= 0:
        return []
    point = cursor if (
        cursor is not None
        and 0 <= cursor[0] < width
        and 0 <= cursor[1] < height
    ) else None
    if intent.kind == "click":
        if point is None:
            return []
        return [{"verb": "click", "parameters": {"x": point[0], "y": point[1]}}]
    if intent.kind == "scroll" and intent.direction:
        amount = intent.amount
        if amount == "page":
            notches = max(1, round(height * 0.85 / 120))
        else:
            notches = max(1, int(amount or 3))
        return [{
            "verb": "scroll",
            "parameters": {"direction": intent.direction, "amount": notches},
        }]
    if intent.kind == "shortcut" and intent.shortcut:
        return [{"verb": "hotkey", "parameters": {"keys": list(intent.shortcut)}}]
    return []
