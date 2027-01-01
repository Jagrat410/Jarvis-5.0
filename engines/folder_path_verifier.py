"""Isolated bridge to the copied MVP's screen and vision observers."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

_REAL_SESSION_FLAGS = (
    "JARVIS_ENABLE_REAL_SESSION",
    "JARVIS_ENABLE_REAL_COMPUTER_E2E",
    "JARVIS_ENABLE_REAL_EXTERNAL_E2E",
    "JARVIS_REAL_CONTROLLED",
)


def contains_target_path(text: str, target_path: str) -> bool:
    """Match a complete normalized Windows path, not a folder-name substring."""
    import ntpath
    import re
    from urllib.parse import unquote

    expected = ntpath.normcase(ntpath.normpath(target_path)).rstrip("\\").casefold()
    if not expected:
        return False

    candidate_text = unquote(str(text or "")).casefold()
    candidate_text = re.sub(r"^file:(?://)?", "", candidate_text)
    candidate_text = candidate_text.replace("/", "\\")
    candidate_text = re.sub(r"^\\(?=[a-z]:\\)", "", candidate_text)
    expected_pattern = r"\\+".join(
        re.escape(part) for part in expected.split("\\")
    )
    pattern = re.compile(
        r"(?<![a-z0-9])" + expected_pattern + r"(?![a-z0-9_.-])",
        re.IGNORECASE,
    )
    return pattern.search(candidate_text) is not None


def explorer_title_matches_target(title: str | None, target_path: str) -> bool:
    """Match the folder basename as a title segment, allowing window suffixes."""
    import ntpath
    import re

    expected = ntpath.basename(ntpath.normpath(target_path)).casefold()
    observed = str(title or "").strip().casefold()
    if not expected or not observed:
        return False
    if observed == expected:
        return True
    pattern = rf"(?<![\w.-]){re.escape(expected)}(?![\w.-])"
    return re.search(pattern, observed, re.IGNORECASE) is not None


def contains_target_segment_without_conflicts(text: str, target_path: str) -> bool:
    """Accept an exact UIA breadcrumb segment only when it has no other path."""
    import ntpath
    import re

    content = str(text or "").replace("/", "\\")
    expected = ntpath.normcase(ntpath.normpath(target_path)).rstrip("\\").casefold()
    leaf = ntpath.basename(expected)
    if not leaf:
        return False
    if not re.search(rf"(?<![\w.-]){re.escape(leaf)}(?![\w.-])", content, re.IGNORECASE):
        return False

    paths = re.findall(r"(?i)\b[a-z]:\\[^\r\n\t<>|\"']+", content)
    normalized_paths = {
        ntpath.normcase(ntpath.normpath(value.strip().rstrip(" .,;)]}"))).rstrip("\\").casefold()
        for value in paths
    }
    return not normalized_paths or normalized_paths == {expected}


def vision_confirms_target(vision: Any, target_path: str) -> bool:
    """Require explicit path or address/breadcrumb evidence from validated vision."""
    if getattr(getattr(vision, "status", None), "value", None) != "success":
        return False
    if float(getattr(vision, "confidence", 0.0) or 0.0) < 0.75:
        return False

    visible_text = getattr(vision, "visible_text", ())
    if isinstance(visible_text, (list, tuple)) and any(
        contains_target_path(value, target_path) for value in visible_text
        if isinstance(value, str)
    ):
        return True

    leaf = Path(target_path).name.casefold()
    elements = getattr(vision, "ui_elements", ())
    for element in elements if isinstance(elements, (list, tuple)) else ():
        labels = " ".join(
            str(getattr(element, field, "") or "")
            for field in ("label", "text", "description")
        ).casefold()
        if (
            leaf
            and leaf in labels
            and any(token in labels for token in ("address", "breadcrumb", "navigation"))
        ):
            return True
    return False


def _worker_environment(api_key: str | None) -> dict[str, str]:
    environment = os.environ.copy()
    environment["JARVIS_MODE"] = "text"
    for flag in _REAL_SESSION_FLAGS:
        environment[flag] = "0"
    if api_key:
        environment["GEMINI_API_KEY"] = api_key
    return environment


def verify_folder_path(
    target_path: str | Path,
    *,
    mvp_root: Path | None = None,
    api_key: str | None = None,
    timeout: float = 75.0,
) -> dict[str, Any]:
    """Ask MVP UIA, then its vision fallback, whether Explorer shows this path."""
    root = mvp_root or Path(__file__).resolve().parents[1] / "jarvis-mvp"
    worker = Path(__file__).with_name("mvp_folder_path_worker.py")
    target = str(Path(target_path).resolve())
    if not (root / "screen_observer.py").is_file() or not (root / "vision_analyzer.py").is_file():
        return {
            "verified": False,
            "method": None,
            "reason": "The copied MVP screen observer or vision analyzer is unavailable.",
        }
    if not worker.is_file():
        return {
            "verified": False,
            "method": None,
            "reason": "The MVP folder-verification worker is unavailable.",
        }

    try:
        result = subprocess.run(
            [sys.executable, "-u", str(worker), str(root.resolve()), target],
            cwd=str(root.resolve()),
            env=_worker_environment(api_key),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "verified": False,
            "method": None,
            "reason": f"Screen verification could not complete ({type(exc).__name__}).",
        }

    for line in reversed(result.stdout.splitlines()):
        try:
            response = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(response, dict) and isinstance(response.get("verified"), bool):
            return response
    reason = "The MVP verification worker returned no valid result."
    if result.returncode:
        reason = f"The MVP verification worker exited with code {result.returncode}."
    return {"verified": False, "method": None, "reason": reason}
