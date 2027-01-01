"""Local visual checks for confirming what is present on the active desktop."""

from __future__ import annotations

import importlib
import os
import time
from typing import Any
from urllib.parse import urlparse


_CAPTURE_INTERVAL_SECONDS = 0.25
_MAX_OCR_DIMENSION = 1600


def _capture_screen() -> Any | None:
    """Capture a screenshot in memory; never persist or upload screen content."""
    try:
        from PIL import ImageGrab

        return ImageGrab.grab(all_screens=True)
    except Exception:
        try:
            import pyautogui

            return pyautogui.screenshot()
        except Exception:
            return None


def _active_window_title() -> str:
    """Read the foreground window title using the local Windows API."""
    if os.name != "nt":
        return ""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [
            wintypes.HWND,
            wintypes.LPWSTR,
            ctypes.c_int,
        ]
        user32.GetWindowTextW.restype = ctypes.c_int
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(min(length + 1, 2048))
        user32.GetWindowTextW(hwnd, buffer, len(buffer))
        return buffer.value
    except Exception:
        return ""


def _ocr_text(image: Any) -> str:
    """Use optional, local Tesseract OCR when both bindings and binary exist."""
    try:
        pytesseract = importlib.import_module("pytesseract")
        resized = image.copy()
        resized.thumbnail((_MAX_OCR_DIMENSION, _MAX_OCR_DIMENSION))
        return str(pytesseract.image_to_string(resized) or "")
    except Exception:
        return ""


def _keywords_for_target(target_name: str, keywords: list[str]) -> list[str]:
    candidates = [item.strip().casefold() for item in keywords
                  if isinstance(item, str) and item.strip()]
    target = target_name.strip()
    parsed = urlparse(target if "://" in target else f"https://{target}")
    host = parsed.hostname or ""
    if host:
        host = host.casefold().removeprefix("www.")
        candidates.append(host)
        domain_label = host.split(".", 1)[0]
        if domain_label:
            candidates.append(domain_label)
    elif target:
        candidates.append(target.casefold())
    return list(dict.fromkeys(value for value in candidates if value))


def _contains_keyword(text: str, keywords: list[str]) -> bool:
    normalized = " ".join(str(text or "").casefold().split())
    return any(keyword in normalized for keyword in keywords)


def verify_screen_state(
    target_name: str,
    keywords: list[str],
    timeout_sec: int = 5,
) -> bool:
    """Verify target text or title is visible after taking a live screenshot.

    OCR is optional and stays local. If Tesseract is unavailable, the active
    window title can still establish a match. A failed screenshot or no match
    within the bounded timeout returns ``False``.
    """
    target = target_name.strip() if isinstance(target_name, str) else ""
    search_terms = _keywords_for_target(
        target,
        keywords if isinstance(keywords, list) else [],
    )
    if not target or not search_terms:
        return False
    try:
        timeout = max(0.0, float(timeout_sec))
    except (TypeError, ValueError):
        timeout = 0.0
    deadline = time.monotonic() + timeout

    while True:
        screenshot = _capture_screen()
        if screenshot is None:
            return False
        visible_text = _ocr_text(screenshot)
        title = _active_window_title()
        if (
            _contains_keyword(visible_text, search_terms)
            or _contains_keyword(title, search_terms)
        ):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(
            _CAPTURE_INTERVAL_SECONDS,
            max(deadline - time.monotonic(), 0.01),
        ))


def verify_visual_transition(
    before_image: Any,
    after_image: Any,
    expected_outcome: str = "",
) -> dict[str, Any]:
    """Compare local screenshots and, when supplied, verify expected visible text."""
    try:
        from PIL import ImageChops, ImageStat

        before_source = getattr(before_image, "image", before_image)
        after_source = getattr(after_image, "image", after_image)
        before = before_source.convert("RGB").resize((96, 96))
        after = after_source.convert("RGB").resize((96, 96))
        difference = ImageChops.difference(before, after)
        mean_change = sum(ImageStat.Stat(difference).mean) / (3 * 255)
        changed = mean_change >= 0.003
    except Exception as exc:
        return {
            "verified": False,
            "status": "unavailable",
            "reason": f"image comparison failed ({type(exc).__name__})",
        }

    expected = " ".join(
        expected_outcome.casefold().split()
    ) if isinstance(expected_outcome, str) else ""
    if expected and len(expected) >= 3:
        before_text_source = getattr(before_image, "text", None)
        after_text_source = getattr(after_image, "text", None)
        before_title = getattr(before_image, "title", None)
        after_title = getattr(after_image, "title", None)
        before_text = " ".join(
            f"{before_text_source if before_text_source is not None else _ocr_text(before_source)} "
            f"{before_title if before_title is not None else _active_window_title()}".casefold().split()
        )
        visible_text = (
            after_text_source
            if after_text_source is not None
            else _ocr_text(after_source)
        )
        title = after_title if after_title is not None else _active_window_title()
        after_text = " ".join(f"{visible_text} {title}".casefold().split())
        if expected in after_text and expected not in before_text:
            return {
                "verified": True,
                "status": "verified",
                "reason": "expected text is visible after the action",
            }

    if changed:
        return {
            "verified": True,
            "status": "verified",
            "reason": "visible screen content changed after the action",
        }
    return {
        "verified": False,
        "status": "unverified",
        "reason": "no visible state change detected",
    }
