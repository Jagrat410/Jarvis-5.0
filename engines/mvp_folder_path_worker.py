"""Verify an opened folder with the copied MVP observer and vision analyzer."""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from folder_path_verifier import (
    contains_target_path,
    contains_target_segment_without_conflicts,
    explorer_title_matches_target,
    vision_confirms_target,
)


def _write(result: dict[str, Any]) -> None:
    sys.__stdout__.write(json.dumps(result, ensure_ascii=True) + "\n")
    sys.__stdout__.flush()


def _is_explorer(application: str | None) -> bool:
    return Path(str(application or "").replace("\\", "/")).name.casefold() == "explorer.exe"


def main() -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    if len(sys.argv) != 3:
        _write({"verified": False, "method": None, "reason": "Invalid worker arguments."})
        return 2

    mvp_root = Path(sys.argv[1]).resolve()
    target_path = str(Path(sys.argv[2]).resolve())
    sys.path.insert(0, str(mvp_root))

    try:
        with redirect_stdout(sys.stderr):
            from computer_control import ComputerController
            from screen_observer import ScreenObserver

            controller = ComputerController()
            observer = ScreenObserver(controller=controller)

            deadline = time.monotonic() + 3.5
            latest_explorer = None
            while time.monotonic() < deadline:
                active = observer.get_active_window()
                if (
                    _is_explorer(active.application)
                    and explorer_title_matches_target(active.title, target_path)
                    and active.window_handle
                ):
                    latest_explorer = active
                    try:
                        text, _partial = controller.read_uia_text_state(
                            active.window_handle,
                        )
                    except Exception:
                        text = ""
                    if (
                        contains_target_path(text, target_path)
                        or contains_target_segment_without_conflicts(text, target_path)
                    ):
                        _write({
                            "verified": True,
                            "method": "uia",
                            "reason": "Explorer title and UI Automation confirm the requested folder.",
                        })
                        return 0
                time.sleep(min(0.35, max(0.0, deadline - time.monotonic())))

            if latest_explorer is None:
                active = observer.get_active_window()
                if (
                    _is_explorer(active.application)
                    and explorer_title_matches_target(active.title, target_path)
                    and active.window_handle
                ):
                    latest_explorer = active
            if latest_explorer is None:
                _write({
                    "verified": False,
                    "method": None,
                    "reason": "No active File Explorer window was observed.",
                })
                return 0

            with redirect_stdout(sys.stderr):
                observation = observer.observe(capture_screenshot=True)
                screenshot_path = observation.screenshot_path
                try:
                    if (
                        not _is_explorer(observation.active_application)
                        or not explorer_title_matches_target(
                            observation.active_window_title, target_path,
                        )
                        or observation.window_handle != latest_explorer.window_handle
                        or not screenshot_path
                    ):
                        _write({
                            "verified": False,
                            "method": None,
                            "reason": "The active window changed before the fallback screenshot was captured.",
                        })
                        return 0
                    if not os.environ.get("GEMINI_API_KEY"):
                        _write({
                            "verified": False,
                            "method": None,
                            "reason": "Explorer UI Automation did not confirm the path and vision is not configured.",
                        })
                        return 0
                    from vision_analyzer import VisionAnalyzer

                    analyzer = VisionAnalyzer()
                    if not getattr(analyzer, "gemini_api_key", None) and not getattr(
                        analyzer, "provider", None
                    ):
                        _write({
                            "verified": False,
                            "method": None,
                            "reason": "Explorer UI Automation did not confirm the path and no vision analyzer is available.",
                        })
                        return 0
                    vision = analyzer.analyze(
                        observation,
                        "Inspect this File Explorer screenshot. Read the address bar or "
                        "breadcrumb navigation, not the folder contents. Identify whether "
                        f"the displayed current path is exactly {target_path!r}. Return "
                        "only visible evidence; do not infer a path from a folder name "
                        "in the file list.",
                    )
                    if vision_confirms_target(vision, target_path):
                        _write({
                            "verified": True,
                            "method": "vision",
                            "reason": "The validated vision observation explicitly identifies the requested path in Explorer navigation.",
                        })
                        return 0
                    reason = "Explorer UIA and vision did not independently confirm the requested current path."
                    if getattr(vision, "errors", None):
                        reason += " Vision fallback was unavailable or inconclusive."
                    _write({"verified": False, "method": "vision", "reason": reason})
                    return 0
                finally:
                    if screenshot_path:
                        try:
                            screenshot = Path(screenshot_path).resolve()
                            allowed_root = (mvp_root / "workspace" / "screenshots").resolve()
                            screenshot.relative_to(allowed_root)
                            screenshot.unlink(missing_ok=True)
                        except (OSError, ValueError) as exc:
                            logging.warning(
                                "Could not remove temporary folder verification screenshot (%s)",
                                type(exc).__name__,
                            )
    except Exception as exc:
        logging.exception("MVP folder path verification failed")
        _write({
            "verified": False,
            "method": None,
            "reason": f"Path verification failed ({type(exc).__name__}).",
        })
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
