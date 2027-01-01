#computer_control.py
import io
import json
import os
import platform
import random
import re
import string
import subprocess
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

if platform.system() == "Windows":
    _WIN_HIDE: dict = {"creationflags": subprocess.CREATE_NO_WINDOW}
else:
    _WIN_HIDE: dict = {}

from core import appidentity, confirm, outcome
from core.accessibility_bridge import (
    AccessibilityBridgeError,
    accessibility_click,
    accessibility_snapshot,
    accessibility_type,
    serialize_element_table,
)
from core.command_parser import LineParseError, LineParser
from core.coordinate_space import normalize_screen_point
from core.execution_policy import (
    has_consequential_intent,
    is_destructive_shortcut,
)
from core.instant_reflex import match_instant_intent, plan_instant_commands
from core.lazyimport import LazyModule, installed
from core.security_guard import (
    SecurityError,
    validate_not_private,
    validate_parameter_paths,
)
from core.verifier import ActionVerifier
from core.visual_loop import (
    ExcludedWindowCapture,
    VisualActionAborted,
    VisualExecutionLoop,
    abort_event,
    begin_abortable_task,
    foreground_window_exclusion_reason,
    end_abortable_task,
    paused_event,
    raise_if_aborted,
    request_pause,
)
from core.window_oracle import WindowOracle

# pyautogui and pyperclip are imported on first USE, not at launch — see
# core/lazyimport.py for why and for what stays the same. The flags still mean
# "is it installed?" and still answer without importing anything.
_PYAUTOGUI = installed("pyautogui")
_PYPERCLIP = installed("pyperclip")


def _configure_pyautogui(module) -> None:
    """Settings that used to sit beside the import, run once when it happens."""
    module.FAILSAFE = True
    module.PAUSE    = 0.05


pyautogui = LazyModule("pyautogui", _configure_pyautogui)
pyperclip = LazyModule("pyperclip")
_LAST_SCROLL: tuple[float, int, int] | None = None
_LAST_JARVIS_MOUSE_POSITION: tuple[int, int] | None = None
_SPECULATIVE_EXECUTION: ContextVar[bool] = ContextVar(
    "jarvis_speculative_execution", default=False
)
_READ_ONLY_ACTIONS = {"uia_snapshot", "screen_find", "parse_commands"}
_SKYDIVE_DRY_RUN = os.environ.get("JARVIS_DRY_RUN", "").strip().casefold() in {
    "1",
    "true",
    "yes",
    "on",
}


@contextmanager
def speculative_context():
    """Mark work as speculative so all desktop-mutating paths reject it."""
    token = _SPECULATIVE_EXECUTION.set(True)
    try:
        yield
    finally:
        _SPECULATIVE_EXECUTION.reset(token)


def _check_observation_available() -> None:
    raise_if_aborted()
    while paused_event.is_set() and not abort_event.is_set():
        time.sleep(0.05)
    raise_if_aborted()


def read_only_observation(action: str, parameters: dict) -> str:
    """Run gated, bounded observation only; no caller enables this by default."""
    if os.environ.get(
        "JARVIS_ENABLE_SPECULATIVE_OBSERVATION", ""
    ).strip().casefold() not in {"1", "true", "yes", "on"}:
        raise RuntimeError("speculative observations are disabled by default")
    normalized_action = str(action).strip().lower()
    if normalized_action not in _READ_ONLY_ACTIONS:
        raise ValueError(f"{normalized_action!r} is not a read-only observation")
    _check_observation_available()
    exclusion_reason = foreground_window_exclusion_reason()
    if exclusion_reason is not None:
        raise ExcludedWindowCapture(exclusion_reason)
    request = dict(parameters)
    request["action"] = normalized_action
    with speculative_context():
        return _computer_control_impl(request)


def _skydive_dry_run_enabled(parameters: dict | None = None) -> bool:
    if parameters is not None and "dry_run" in parameters:
        value = parameters.get("dry_run")
        return value is True or str(value).strip().casefold() in {"1", "true", "yes", "on"}
    return _SKYDIVE_DRY_RUN


def _external_keyboard_input_detected() -> bool:
    if platform.system() != "Windows":
        return False
    try:
        import ctypes

        user32 = ctypes.windll.user32
        key_codes = (
            0x01, 0x02, 0x08, 0x09, 0x0D,
            0x10, 0x11, 0x12, 0x20,
            *range(0x25, 0x2A),
            *range(0x30, 0x3A),
            *range(0x41, 0x5B),
            *range(0x70, 0x88),
        )
        return any(bool(user32.GetAsyncKeyState(code) & 0x8000) for code in key_codes)
    except Exception:
        return False


def _before_os_input(action_name: str, args: object = None) -> str | None:
    """Dry-run, abort, and human-yield guard before real desktop input."""
    if _SPECULATIVE_EXECUTION.get():
        raise RuntimeError(f"speculative execution cannot perform {action_name}")
    raise_if_aborted()
    if paused_event.is_set():
        print(
            "[Skydive][YIELD] Desktop control paused; "
            "call resume() or wait for human control."
        )
        while paused_event.is_set() and not abort_event.is_set():
            time.sleep(0.05)
        raise_if_aborted()

    if _SKYDIVE_DRY_RUN:
        message = f"[Skydive][DRY-RUN] Would execute: {action_name}({args})"
        print(message)
        return json.dumps({
            "success": True,
            "status": "accepted",
            "dry_run": True,
            "action": action_name,
            "args": args,
        })

    try:
        position = pyautogui.position()
        current = (int(position.x), int(position.y))
        global _LAST_JARVIS_MOUSE_POSITION
        if (
            _LAST_JARVIS_MOUSE_POSITION is not None
            and (
                abs(current[0] - _LAST_JARVIS_MOUSE_POSITION[0]) > 12
                or abs(current[1] - _LAST_JARVIS_MOUSE_POSITION[1]) > 12
            )
        ):
            request_pause()
            print(
                "[Skydive][YIELD] Human mouse movement detected; "
                "pausing desktop control."
            )
            while paused_event.is_set() and not abort_event.is_set():
                time.sleep(0.05)
            raise_if_aborted()
        if _external_keyboard_input_detected():
            request_pause()
            print(
                "[Skydive][YIELD] Human keyboard/mouse input detected; "
                "pausing desktop control."
            )
            while paused_event.is_set() and not abort_event.is_set():
                time.sleep(0.05)
            raise_if_aborted()
    except VisualActionAborted:
        raise
    except Exception:
        pass
    return None

def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


_BASE         = _base_dir()
_CONFIG_PATH  = _BASE / "config" / "api_keys.json"
_MEMORY_PATH  = _BASE / "memory" / "long_term.json"

def _load_config() -> dict:
    try:
        return json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}

def _platform_os() -> str:
    return {"Windows": "windows", "Darwin": "mac", "Linux": "linux"}.get(
        platform.system(), "linux"
    )

def _get_os() -> str:
    return _load_config().get("os_system", _platform_os()).lower()


def _get_api_key() -> str:
    return _load_config().get("gemini_api_key", "")

_SAFE_SCREENSHOT_ROOTS = (
    Path.home(),
)

def _safe_screenshot_path(requested: str | None) -> Path:
    fallback = validate_not_private(
        Path.home() / "Desktop" / "jarvis_screenshot.png"
    )
    if not requested:
        return fallback
    try:
        p = validate_not_private(Path(requested).expanduser())
        for root in _SAFE_SCREENSHOT_ROOTS:
            if p.is_relative_to(root.resolve()):
                p.parent.mkdir(parents=True, exist_ok=True)
                return p
    except SecurityError:
        raise
    except Exception:
        pass
    return fallback

def _require_pyautogui():
    """Refuse early, with the sentence that says what to install.

    The import itself is the module `__getattr__`'s job; this stays exactly
    what it was — the check that turns a missing optional dependency into an
    instruction rather than a traceback.
    """
    if not _PYAUTOGUI:
        raise RuntimeError("PyAutoGUI not installed. Run: pip install pyautogui")


def _require_pyperclip() -> bool:
    """Is the clipboard usable? Returns a bool rather than raising, because
    every caller already has a hotkey fallback written for the case where it
    is not — turning that into an exception would break the path built to
    survive it."""
    return _PYPERCLIP

_FIRST_NAMES = [
    "Alex", "Jordan", "Taylor", "Morgan", "Casey", "Riley", "Drew", "Quinn",
    "Avery", "Blake", "Cameron", "Dakota", "Emerson", "Finley", "Harper",
]
_ACTION_VERIFIER = ActionVerifier()
_WINDOW_ORACLE = WindowOracle()
_VISUAL_EXECUTION_LOOP = VisualExecutionLoop()
_LAST_NAMES = [
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller",
    "Davis", "Wilson", "Moore", "Taylor", "Anderson", "Thomas", "Jackson",
]
_DOMAINS = ["gmail.com", "yahoo.com", "outlook.com", "proton.me", "mail.com"]


def _random_data(data_type: str) -> str:
    dt = data_type.lower().strip()

    if dt == "first_name":
        return random.choice(_FIRST_NAMES)

    if dt == "last_name":
        return random.choice(_LAST_NAMES)

    if dt == "name":
        return f"{random.choice(_FIRST_NAMES)} {random.choice(_LAST_NAMES)}"

    if dt == "email":
        first = random.choice(_FIRST_NAMES).lower()
        last  = random.choice(_LAST_NAMES).lower()
        num   = random.randint(10, 999)
        return f"{first}.{last}{num}@{random.choice(_DOMAINS)}"

    if dt == "username":
        return f"{random.choice(_FIRST_NAMES).lower()}{random.randint(100, 9999)}"

    if dt == "password":
        chars = string.ascii_letters + string.digits + "!@#$%"
        raw   = (
            random.choice(string.ascii_uppercase)
            + random.choice(string.digits)
            + random.choice("!@#$%")
            + "".join(random.choices(chars, k=9))
        )
        return "".join(random.sample(raw, len(raw)))

    if dt == "phone":
        return f"+1{random.randint(200,999)}{random.randint(1_000_000, 9_999_999)}"

    if dt == "birthday":
        y = random.randint(1980, 2000)
        m = random.randint(1, 12)
        d = random.randint(1, 28)
        return f"{m:02d}/{d:02d}/{y}"

    if dt == "address":
        num    = random.randint(100, 9999)
        street = random.choice(["Main St", "Oak Ave", "Park Blvd", "Elm St", "Cedar Ln"])
        return f"{num} {street}"

    if dt == "zip_code":
        return str(random.randint(10000, 99999))

    if dt == "city":
        return random.choice(["New York", "Los Angeles", "Chicago", "Houston", "Phoenix"])

    return f"random_{data_type}_{random.randint(1000, 9999)}"

def _user_profile() -> dict:
    """Read identity fields from long-term memory."""
    try:
        if _MEMORY_PATH.exists():
            data     = json.loads(_MEMORY_PATH.read_text(encoding="utf-8"))
            identity = data.get("identity", {})
            return {k: v.get("value", "") for k, v in identity.items()}
    except Exception:
        pass
    return {}

def _type(text: str, interval: float = 0.03) -> str:
    raise_if_aborted()
    intercepted = _before_os_input("type", {"text": text, "interval": interval})
    if intercepted is not None:
        return intercepted
    _require_pyautogui()
    if abort_event.wait(0.3):
        raise_if_aborted()
    pyautogui.typewrite(text, interval=interval)
    raise_if_aborted()
    return f"Typed: {text[:60]}{'…' if len(text) > 60 else ''}"


def _smart_type(text: str, clear_first: bool = True) -> str:
    raise_if_aborted()
    intercepted = _before_os_input(
        "smart_type",
        {"text": text, "clear_first": clear_first},
    )
    if intercepted is not None:
        return intercepted
    _require_pyautogui()
    if clear_first:
        _clear_field()
        if abort_event.wait(0.1):
            raise_if_aborted()

    if len(text) > 20 and _require_pyperclip():
        pyperclip.copy(text)
        if abort_event.wait(0.1):
            raise_if_aborted()
        paste_key = "command" if _get_os() == "mac" else "ctrl"
        raise_if_aborted()
        pyautogui.hotkey(paste_key, "v")
        raise_if_aborted()
        return f"Smart-typed (clipboard): {text[:60]}{'…' if len(text) > 60 else ''}"

    pyautogui.typewrite(text, interval=0.04)
    raise_if_aborted()
    return f"Smart-typed: {text[:60]}{'…' if len(text) > 60 else ''}"


def _click(x=None, y=None, button: str = "left", clicks: int = 1) -> str:
    global _LAST_JARVIS_MOUSE_POSITION
    raise_if_aborted()
    intercepted = _before_os_input(
        "click",
        {"x": x, "y": y, "button": button, "clicks": clicks},
    )
    if intercepted is not None:
        return intercepted
    _require_pyautogui()
    if x is not None and y is not None:
        pyautogui.click(x, y, button=button, clicks=clicks)
        _LAST_JARVIS_MOUSE_POSITION = (int(x), int(y))
        return f"{'Double-c' if clicks == 2 else 'C'}licked ({x}, {y}) [{button}]"
    pyautogui.click(button=button, clicks=clicks)
    position = pyautogui.position()
    _LAST_JARVIS_MOUSE_POSITION = (int(position.x), int(position.y))
    return f"Clicked at current position [{button}]"


def _hotkey(*keys) -> str:
    raise_if_aborted()
    intercepted = _before_os_input("hotkey", {"keys": list(keys)})
    if intercepted is not None:
        return intercepted
    _require_pyautogui()
    pyautogui.hotkey(*keys)
    return f"Hotkey: {'+'.join(keys)}"


def _press(key: str) -> str:
    raise_if_aborted()
    intercepted = _before_os_input("press", {"key": key})
    if intercepted is not None:
        return intercepted
    _require_pyautogui()
    pyautogui.press(key)
    return f"Pressed: {key}"


def _scroll(direction: str = "down", amount: int = 3) -> str:
    raise_if_aborted()
    intercepted = _before_os_input(
        "scroll",
        {"direction": direction, "amount": amount},
    )
    if intercepted is not None:
        return intercepted
    _require_pyautogui()
    vertical   = direction in ("up", "down")
    clicks     = amount if direction in ("up", "right") else -amount
    pyautogui.scroll(clicks) if vertical else pyautogui.hscroll(clicks)
    return f"Scrolled {direction} ×{amount}"


def _record_scroll(direction: str, amount: int) -> None:
    global _LAST_SCROLL
    dx = amount if direction == "right" else -amount if direction == "left" else 0
    dy = amount if direction == "down" else -amount if direction == "up" else 0
    _LAST_SCROLL = (time.monotonic(), dx, dy)


def try_instant_reflex(
    text: str,
    *,
    has_ref_target: bool = False,
    expected_outcome: str = "",
    player=None,
    speak=None,
) -> str | None:
    """Run an exact local reflex, or return None for the existing vision path."""
    if has_ref_target:
        return None
    intent = match_instant_intent(text, last_scroll=_LAST_SCROLL)
    if intent is None:
        return None
    width, height = pyautogui.size()
    cursor = pyautogui.position() if intent.kind in {"click", "scroll"} else None
    commands = plan_instant_commands(
        intent,
        width=int(width),
        height=int(height),
        cursor=cursor,
    )
    if not commands:
        return None
    for command in commands:
        verb = command["verb"]
        command_params = command["parameters"]
        if not isinstance(command_params, dict):
            return None
        if verb == "click":
            return _run_visual_action(
                "screen_click",
                lambda x=command_params["x"], y=command_params["y"]: _click(x, y),
                expected_outcome=expected_outcome or "click at current pointer",
                player=player,
                speak=speak,
                target_to_dismiss=expected_outcome or "click here",
            )
        if verb == "scroll":
            direction = str(command_params["direction"])
            amount = int(command_params["amount"])

            def execute_scroll(direction=direction, amount=amount) -> str:
                result = _scroll(direction=direction, amount=amount)
                _record_scroll(direction, amount)
                return result

            return _run_visual_action(
                "scroll",
                execute_scroll,
                expected_outcome=expected_outcome or f"scroll {direction}",
                player=player,
                speak=speak,
            )
        if verb == "hotkey":
            keys = command_params["keys"]
            return _run_visual_action(
                "hotkey",
                lambda keys=keys: _hotkey(*keys),
                expected_outcome=expected_outcome or "tab navigation",
                player=player,
                speak=speak,
            )
    return None


def _move(x: int, y: int, duration: float = 0.3) -> str:
    global _LAST_JARVIS_MOUSE_POSITION
    raise_if_aborted()
    intercepted = _before_os_input(
        "move",
        {"x": x, "y": y, "duration": duration},
    )
    if intercepted is not None:
        return intercepted
    _require_pyautogui()
    pyautogui.moveTo(x, y, duration=duration)
    _LAST_JARVIS_MOUSE_POSITION = (int(x), int(y))
    return f"Mouse → ({x}, {y})"


def _drag(x1: int, y1: int, x2: int, y2: int, duration: float = 0.5) -> str:
    global _LAST_JARVIS_MOUSE_POSITION
    raise_if_aborted()
    intercepted = _before_os_input(
        "drag",
        {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "duration": duration},
    )
    if intercepted is not None:
        return intercepted
    _require_pyautogui()
    pyautogui.moveTo(x1, y1, duration=0.2)
    pyautogui.dragTo(x2, y2, duration=duration, button="left")
    _LAST_JARVIS_MOUSE_POSITION = (int(x2), int(y2))
    return f"Dragged ({x1},{y1}) → ({x2},{y2})"


def _clipboard_get() -> str:
    if _require_pyperclip():
        return pyperclip.paste()
    _hotkey("ctrl", "c")
    time.sleep(0.2)
    return "(copied — pyperclip unavailable for read)"


def _clipboard_paste(text: str) -> str:
    intercepted = _before_os_input("paste", {"text": text})
    if intercepted is not None:
        return intercepted
    if _require_pyperclip():
        pyperclip.copy(text)
        time.sleep(0.1)
        _require_pyautogui()
        paste_key = "command" if _get_os() == "mac" else "ctrl"
        pyautogui.hotkey(paste_key, "v")
        return f"Pasted: {text[:60]}{'…' if len(text) > 60 else ''}"
    return "pyperclip not available"


def _screenshot(save_path: str | None = None) -> str:
    _require_pyautogui()
    path = _safe_screenshot_path(save_path)
    img  = pyautogui.screenshot()
    img.save(str(path))
    return f"Screenshot saved: {path}"


def _run_visual_action(
    action_name: str,
    operation,
    *,
    expected_outcome: str = "",
    player=None,
    speak=None,
    preserve_json: bool = False,
    retry_safe: bool = False,
    target_to_dismiss: str | None = None,
) -> str:
    if _SPECULATIVE_EXECUTION.get():
        raise RuntimeError(f"speculative execution cannot perform {action_name}")

    def report_progress(message: str) -> None:
        if player is not None:
            player.write_log(f"SYS: {message}")

    result = _VISUAL_EXECUTION_LOOP.execute(
        operation,
        expected_outcome=expected_outcome,
        retry_safe=retry_safe,
        abort=abort_event,
        on_status=report_progress,
        step_name=action_name,
        manage_abort=False,
        allow_without_capture=action_name in {
            "uia_click",
            "uia_type",
            "click_element",
        },
        target_to_dismiss=target_to_dismiss,
    )
    if result.verified:
        message = f"Verified desktop action: {action_name}."
        print(f"[ComputerControl] {message} {result.reason}")
    elif result.aborted:
        message = f"Computer action aborted: {action_name}."
        print(f"[ComputerControl] {message} {result.reason}")
    elif result.modal_detected:
        message = (
            f"I detected a possible error dialog after {action_name} and stopped "
            "without clicking it."
        )
        print(f"[ComputerControl] {message}")
    elif result.attempts == 0:
        message = result.action_result
        print(f"[ComputerControl] {message} {result.reason}")
    else:
        message = f"I could not visually verify {action_name}; I did not repeat the input."
        print(f"[ComputerControl] {message} {result.reason}")

    diagnostic = (
        f"{message} Diagnostic: {result.reason} "
        f"(attempts={result.attempts}, visual_verified={result.verified}, "
        f"modal_detected={result.modal_detected}, aborted={result.aborted})."
    )
    if player is not None:
        try:
            player.write_log(diagnostic)
        except Exception as exc:
            print(f"[ComputerControl] Could not write visual status: {type(exc).__name__}")
    explicit_error = _is_explicit_visual_action_error(result)
    if speak is not None and (
        result.aborted or result.modal_detected or explicit_error
    ):
        try:
            speak(message)
        except Exception as exc:
            print(f"[ComputerControl] Could not narrate visual status: {type(exc).__name__}")
    if preserve_json:
        try:
            payload = json.loads(result.action_result)
        except (TypeError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, dict):
            payload["visual_verification"] = {
                "verified": result.verified,
                "attempts": result.attempts,
                "modal_detected": result.modal_detected,
                "reason": result.reason,
            }
            if result.aborted:
                payload["success"] = False
                payload["status"] = "aborted"
                payload["verified"] = False
                payload["aborted"] = True
            return json.dumps(payload, ensure_ascii=False)
    if result.aborted:
        return json.dumps({
            "success": False,
            "status": "aborted",
            "verified": False,
            "aborted": True,
            "action": action_name,
            "reason": result.reason,
        }, ensure_ascii=False)
    if result.verified:
        return f"{result.action_result} Visual verification passed: {result.reason}."
    return f"{result.action_result} Visual verification failed: {result.reason}."


def _is_explicit_visual_action_error(result) -> bool:
    try:
        payload = json.loads(result.action_result)
    except (TypeError, json.JSONDecodeError):
        payload = None
    if isinstance(payload, dict):
        if payload.get("success") is True or payload.get("ok") is True:
            return False
        status = str(payload.get("status", "")).casefold()
        return (
            payload.get("success") is False
            or payload.get("ok") is False
            or status in {"error", "failed", "rejected"}
        )
    return result.attempts == 0


def _preclick_highlight(
    params: dict,
    player,
    x,
    y,
    default_label: str = "",
) -> None:
    if params.get("highlight_before_click") is not True:
        return
    show_pointer = getattr(player, "show_pointer", None)
    if (
        not callable(show_pointer)
        or isinstance(x, bool) or not isinstance(x, int)
        or isinstance(y, bool) or not isinstance(y, int)
        or not (0 <= x <= 100_000 and 0 <= y <= 100_000)
    ):
        return
    label = params.get("highlight_label") or default_label
    try:
        shown = show_pointer(x, y, str(label)[:72], 300, "highlight")
    except Exception as exc:
        print(f"[ComputerControl] Target highlight unavailable: {type(exc).__name__}")
        return
    if shown and abort_event.wait(0.35):
        raise_if_aborted()


def _uia_rect_center(value) -> tuple[int, int] | None:
    if isinstance(value, dict):
        bounds = {
            str(key).casefold().replace("_", "").replace(" ", ""): item
            for key, item in value.items()
        }
        if all(key in bounds for key in ("x", "y", "width", "height")):
            x, y = bounds["x"], bounds["y"]
            width, height = bounds["width"], bounds["height"]
        elif all(key in bounds for key in ("left", "top", "right", "bottom")):
            x, y = bounds["left"], bounds["top"]
            width = bounds["right"] - x
            height = bounds["bottom"] - y
        else:
            return None
    elif isinstance(value, (list, tuple)) and len(value) == 4:
        x, y, width, height = value
    else:
        return None
    coordinates = (x, y, width, height)
    if any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in coordinates):
        return None
    if width < 0 or height < 0:
        return None
    return round(x + width / 2), round(y + height / 2)


def _find_uia_target_center(snapshot: dict, target: str) -> tuple[int, int] | None:
    _app_name, window_rect = _foreground_window_details()
    normalized_table = serialize_element_table(
        snapshot,
        window_rect=(
            {
                "left": window_rect[0],
                "top": window_rect[1],
                "right": window_rect[2],
                "bottom": window_rect[3],
            }
            if window_rect is not None
            else None
        ),
    )
    target_words = re.findall(r"[a-z0-9]+", target.casefold())
    for element in normalized_table:
        labels = " ".join(
            str(element.get(key, "")).casefold()
            for key in ("name", "role", "value")
        )
        if target_words and all(word in labels for word in target_words):
            rect = element["rect"]
            return (
                rect["x"] + rect["w"] // 2,
                rect["y"] + rect["h"] // 2,
            )

    data = snapshot.get("data") if isinstance(snapshot, dict) else None
    target_words = re.findall(r"[a-z0-9]+", target.casefold())
    label_keys = {
        "name", "label", "text", "title", "accessible_name",
        "automation_id", "description", "role", "control_type",
    }
    bounds_keys = {
        "bounds", "bounding_rect", "bounding_rectangle", "boundingrectangle",
        "rect", "rectangle", "bbox",
    }

    def visit(node):
        if isinstance(node, dict):
            labels = " ".join(
                str(value).casefold()
                for key, value in node.items()
                if key.casefold() in label_keys and isinstance(value, (str, int))
            )
            if target_words and all(word in labels for word in target_words):
                for key, value in node.items():
                    if key.casefold() in bounds_keys:
                        center = _uia_rect_center(value)
                        if center is not None:
                            return center
                center = _uia_rect_center(node)
                if center is not None:
                    return center
            for value in node.values():
                match = visit(value)
                if match is not None:
                    return match
        elif isinstance(node, list):
            for item in node:
                match = visit(item)
                if match is not None:
                    return match
        return None

    return visit(data)


def _foreground_window_details() -> tuple[str, tuple[int, int, int, int] | None]:
    try:
        snapshot = _WINDOW_ORACLE.capture_window_snapshot()
        foreground = snapshot.windows.get(snapshot.foreground_hwnd)
        if foreground is None:
            return "", None
        app_name = foreground.process_name or foreground.title
        if app_name.casefold().endswith(".exe"):
            app_name = app_name[:-4]
        return app_name, foreground.rect
    except Exception as exc:
        print(f"[ComputerControl] Foreground window lookup unavailable ({type(exc).__name__})")
        return "", None


def _current_element_table(params: dict) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    foreground_app, window_rect = _foreground_window_details()
    app_name = str(params.get("app_name") or foreground_app or "Desktop")
    snapshot = accessibility_snapshot(
        app_name,
        window_id=params.get("window_id"),
    )
    table = serialize_element_table(
        snapshot,
        window_rect=(
            {
                "left": window_rect[0],
                "top": window_rect[1],
                "right": window_rect[2],
                "bottom": window_rect[3],
            }
            if window_rect is not None
            else None
        ),
    )
    return app_name, snapshot, table


def _click_element(params: dict, *, player=None, speak=None) -> str:
    element_id = params.get("id", params.get("element_id"))
    if isinstance(element_id, bool) or not isinstance(element_id, (str, int)):
        return outcome.failed(
            "computer_control",
            "click_element requires an id from the current uia_snapshot element_table",
            operation="click_element",
            verified=False,
        )
    requested_id = str(element_id)
    try:
        _app_name, _snapshot, table = _current_element_table(params)
    except Exception as exc:
        return outcome.unverified(
            "click_element",
            f"the active accessibility table could not be read ({type(exc).__name__})",
            element_id=requested_id,
            verified=False,
        )
    element = next((row for row in table if row["id"] == requested_id), None)
    if element is None:
        return outcome.unverified(
            "click_element",
            "the requested element id is not present in the fresh accessibility table",
            element_id=requested_id,
            verified=False,
        )
    rect = element["rect"]
    center = (rect["x"] + rect["w"] // 2, rect["y"] + rect["h"] // 2)
    try:
        center = _clamp_to_primary_screen(*center)
    except Exception as exc:
        return outcome.unverified(
            "click_element",
            f"element coordinates could not be bounded ({type(exc).__name__})",
            element_id=requested_id,
            verified=False,
        )
    label = element["name"] or element["role"]
    return _run_visual_action(
        "click_element",
        lambda: _click(x=center[0], y=center[1]),
        expected_outcome=str(params.get("expected_outcome") or label),
        player=player,
        speak=speak,
    )


def _clamp_to_primary_screen(x: int, y: int) -> tuple[int, int]:
    width, height = pyautogui.size()
    width, height = int(width), int(height)
    if width <= 0 or height <= 0:
        raise RuntimeError("The primary screen dimensions are unavailable.")
    point = normalize_screen_point(
        x,
        y,
        source_size=(width, height),
        target_size=(width, height),
    )
    if point is None:
        raise RuntimeError("The screen point could not be normalized.")
    return point


def _resolve_point_at_coordinates(params: dict) -> tuple[int, int, str | None]:
    x, y = params.get("x"), params.get("y")
    if x is not None and y is not None:
        return x, y, None
    if (x is None) != (y is None):
        return 0, 0, "both x and y coordinates are required when either is provided"

    target = str(
        params.get("description") or params.get("target") or params.get("label") or ""
    ).strip()
    if not target:
        return 0, 0, "provide a named target or both x and y coordinates"

    try:
        snapshot = accessibility_snapshot(
            params.get("app_name") or "Desktop",
            window_id=params.get("window_id"),
            timeout=2.0,
        )
        center = _find_uia_target_center(snapshot, target)
    except Exception as exc:
        print(f"[ComputerControl] UIA target lookup unavailable ({type(exc).__name__})")
        center = None

    normalized_target = target.casefold()
    if center is None and (
        "taskbar" in normalized_target
        or "start" in normalized_target
    ):
        try:
            width, height = pyautogui.size()
            # Start is centered on common Windows taskbars; this is only a
            # fallback when UI Automation did not provide target geometry.
            center = (int(width) // 2, int(height) - 24)
        except Exception as exc:
            return 0, 0, f"primary-screen fallback is unavailable ({type(exc).__name__})"
    if center is None:
        return 0, 0, f"no accessible geometry was found for '{target}'"

    try:
        x, y = _clamp_to_primary_screen(*center)
    except Exception as exc:
        return 0, 0, f"resolved target coordinates could not be bounded ({type(exc).__name__})"
    return x, y, None


def _point_at(params: dict, player) -> str:
    show_pointer = getattr(player, "show_pointer", None)
    if not callable(show_pointer):
        return json.dumps({
            "success": False,
            "status": "unavailable",
            "action": "visual_guide",
            "guide_requested": False,
            "clicked": False,
            "verified": False,
            "reason": "The UI does not expose a visual pointer overlay.",
        })

    from core.action_gateway import ActionGateway
    from core.computer_actions import ActionExecutor
    from core.computer_control import ComputerController

    x, y, resolution_error = _resolve_point_at_coordinates(params)
    if resolution_error:
        return json.dumps({
            "success": False,
            "status": "unverified",
            "action": "visual_guide",
            "guide_requested": False,
            "clicked": False,
            "verified": False,
            "reason": resolution_error,
        })
    target_label = (
        params.get("label")
        or params.get("description")
        or params.get("target")
        or ""
    )
    args = {
        "x": x,
        "y": y,
        "label": str(target_label)[:72],
        "duration_ms": params.get("duration_ms", 1600),
        "mode": "pointer",
    }
    result = ActionGateway(
        executor=ActionExecutor(
            controller=ComputerController(pointer_callback=show_pointer),
        ),
    ).execute({"action": "point_at", **args})
    if not result.success:
        return json.dumps({
            "success": False,
            "status": result.status,
            "action": "visual_guide",
            "guide_requested": False,
            "clicked": False,
            "verified": False,
            "reason": result.message,
        })
    return json.dumps({
        "success": True,
        "status": "guide_requested",
        "action": "visual_guide",
        "guide_requested": True,
        "clicked": False,
        "verified": False,
        "verification": "not_applicable",
        "message": result.message,
        "point": {"x": args["x"], "y": args["y"]},
    })


def _clear_field() -> str:
    raise_if_aborted()
    intercepted = _before_os_input("clear_field", {})
    if intercepted is not None:
        return intercepted
    _require_pyautogui()
    select_key = "command" if _get_os() == "mac" else "ctrl"
    pyautogui.hotkey(select_key, "a")
    if abort_event.wait(0.1):
        raise_if_aborted()
    pyautogui.press("delete")
    return "Field cleared"

def _focus_window(title: str) -> str:
    def verified_result() -> str:
        verification = _ACTION_VERIFIER.verify_ui(
            title,
            timeout=1.0,
            poll_interval=0.1,
        )
        if verification.get("verified") is True:
            return outcome.done(
                "computer_control",
                operation="focus_window",
                title=title,
                verified=True,
                verification=verification.get("verification", "window_presence"),
            )
        return outcome.unverified(
            "computer_control",
            "the focus request was sent, but no matching foreground/window evidence was found",
            operation="focus_window",
            title=title,
            verified=False,
            diagnostic=verification.get("reason", "no matching window"),
        )

    os_name = _get_os()

    if os_name == "windows":
        try:
            escaped_title = title.replace("'", "''")
            script = (
                f"(New-Object -ComObject WScript.Shell).AppActivate('{escaped_title}')"
            )
            window_before = (
                _WINDOW_ORACLE.capture_window_snapshot()
                if _WINDOW_ORACLE.available
                else None
            )
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, timeout=5, check=False, **_WIN_HIDE,
            )
            if result.returncode != 0:
                return outcome.failed(
                    "computer_control",
                    "Windows could not send the focus request",
                    operation="focus_window",
                    title=title,
                    verified=False,
                    diagnostic=f"exit_code_{result.returncode}",
                )
            if window_before is not None:
                verification = _WINDOW_ORACLE.verify_launch_or_focus(
                    window_before,
                    title,
                    timeout=1.5,
                    poll_interval=0.1,
                    action="focus_window",
                )
                if verification.verified:
                    return outcome.done(
                        "computer_control",
                        operation="focus_window",
                        title=title,
                        verified=True,
                        verification=verification.method,
                        matched_hwnd=verification.matched_hwnd,
                    )
                return outcome.unverified(
                    "computer_control",
                    "the focus request was sent, but the foreground window did not change",
                    operation="focus_window",
                    title=title,
                    verified=False,
                    diagnostic=verification.reason,
                    window_verification=verification.as_dict(),
                )
            return verified_result()
        except Exception as e:
            return outcome.failed(
                "computer_control",
                f"Windows focus request failed ({type(e).__name__})",
                operation="focus_window",
                title=title,
                verified=False,
                diagnostic=type(e).__name__,
            )

    if os_name == "mac":
        script = (
            f'tell application "System Events" to '
            f'set frontmost of (first process whose name contains "{title}") to true'
        )
        try:
            result = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True, timeout=5, check=False,
            )
            if result.returncode != 0:
                return outcome.failed(
                    "computer_control",
                    "macOS could not send the focus request",
                    operation="focus_window",
                    title=title,
                    verified=False,
                    diagnostic=f"exit_code_{result.returncode}",
                )
            return verified_result()
        except Exception as e:
            return outcome.failed(
                "computer_control",
                f"macOS focus request failed ({type(e).__name__})",
                operation="focus_window",
                title=title,
                verified=False,
                diagnostic=type(e).__name__,
            )

    if os_name == "linux":
        try:
            result = subprocess.run(
                ["wmctrl", "-a", title],
                capture_output=True, timeout=5, check=False,
            )
            if result.returncode == 0:
                return verified_result()
        except FileNotFoundError:
            pass
        try:
            result = subprocess.run(
                ["xdotool", "search", "--name", title, "windowactivate"],
                capture_output=True, timeout=5, check=False,
            )
            if result.returncode == 0:
                return verified_result()
            return outcome.unverified(
                "computer_control",
                "no matching window could be focused",
                operation="focus_window",
                title=title,
                verified=False,
                diagnostic=f"exit_code_{result.returncode}",
            )
        except FileNotFoundError:
            return outcome.failed(
                "computer_control",
                "focus_window on Linux requires wmctrl or xdotool",
                operation="focus_window",
                title=title,
                verified=False,
            )
        except Exception as e:
            return outcome.failed(
                "computer_control",
                f"Linux focus request failed ({type(e).__name__})",
                operation="focus_window",
                title=title,
                verified=False,
                diagnostic=type(e).__name__,
            )

    return outcome.failed(
        "computer_control",
        f"focus_window is unsupported on {os_name}",
        operation="focus_window",
        title=title,
        verified=False,
    )

def _close_app(app_name: str, confirmed_index: int | None = None) -> str:
    """Close the application the user named — that one, and never this one.

    THE BUG THIS REPLACES
        `computer_settings.close_app` was two lines:

            if _OS == "Darwin": pyautogui.hotkey("command", "q")
            else:               pyautogui.hotkey("alt", "f4")

        No target. It sent Alt+F4 to whatever window had focus, and while
        somebody is talking to the assistant the window with focus is very
        often the assistant — which is why people reported that asking it to
        close an app closed JARVIS itself. It also returned nothing at all, so
        the model announced a success it had no information about.

        The keystroke is not fixable by aiming it better. "The focused window"
        is the wrong idea: the user named an application, so the application is
        what should be found and asked to close.

    HOW THIS ONE BEHAVES
        * The name is matched against what is actually RUNNING — no list of
          applications, so anything on any machine in any country works.
        * The assistant's own process tree is never a candidate. When the only
          thing matching is the assistant, that is said out loud rather than
          obeyed.
        * Two equally good matches is a question, not a coin toss. Closing the
          wrong window loses somebody's unsaved work.
        * It asks politely — WM_CLOSE on Windows, SIGTERM elsewhere — so an
          application with unsaved changes gets to say so, and it NEVER
          escalates to a kill.
        * It then checks whether the process is gone, and answers `done` only
          if it is.
    """
    if _SPECULATIVE_EXECUTION.get():
        raise RuntimeError("speculative execution cannot close applications")
    app_name = (app_name or "").strip()
    if not app_name:
        return outcome.failed("close_app", "no application name was given")

    if not appidentity._PSUTIL:
        return outcome.failed(
            "close_app",
            "psutil is not installed, so running applications cannot be found "
            "- run: pip install psutil",
            app=app_name,
        )

    matches = appidentity.running(app_name)

    if not matches:
        # Nothing, or nothing that is not us. Telling those two apart matters:
        # "it is not running" and "the only thing by that name is me" need
        # completely different sentences.
        including_self = appidentity.running(app_name, include_self=True)
        if any(m.is_self for m in including_self):
            return outcome.failed(
                "close_app",
                "the only thing matching that name is the assistant itself, "
                "and it will not close itself - if the user really wants the "
                "assistant closed they should close its window themselves",
                app=app_name,
            )
        return outcome.failed(
            "close_app",
            "no running application matches that name - it may already be "
            "closed, or be running under a different name",
            app=app_name,
        )

    # Group by process NAME, because twenty `opera.exe` are one application
    # with nineteen helpers, not twenty applications — and closing "Opera"
    # means all of them. `matches` is already best-first, so insertion order
    # here ranks the groups.
    by_name: dict[str, list] = {}
    for match in matches:
        by_name.setdefault(match.label, []).append(match)

    ranked = list(by_name.items())          # [(name, [matches...]), ...]
    target_name, group = ranked[0]

    # Two DIFFERENT applications that answer equally well is a question, not a
    # coin toss. Only when they tie: "discord" beating "discordcanary" on an
    # exact match is a clear winner and interrupting the user to confirm it
    # would be the assistant refusing to do an unambiguous thing.
    if len(ranked) > 1 and not confirmed_index:
        best_score = group[0].score
        tied = [name for name, ms in ranked if ms[0].score == best_score]
        if len(tied) > 1:
            return outcome.ask(
                "close_app",
                f"more than one application matches '{app_name}' equally well: "
                f"{', '.join(tied[:4])} - which one should be closed?",
                app=app_name, candidates=len(tied),
            )
        print(f"[ComputerControl] close_app: '{app_name}' -> {target_name} "
              f"(also matched: {', '.join(n for n, _ in ranked[1:5])})")

    closed, still_open, uncertain, reason = 0, 0, 0, ""
    for match in group:
        _, detail = appidentity.request_close(match)
        process_result = _ACTION_VERIFIER.process_terminated(match.pid)
        if process_result["verified"]:
            closed += 1
        else:
            still_open += 1
            if process_result["status"] == "unknown":
                uncertain += 1
                reason = reason or (
                    "the process table could not confirm whether the process "
                    "terminated"
                )
            else:
                reason = reason or detail or "the process is still running"

    if closed and not still_open:
        return outcome.done(
            "close_app", app=app_name, closed=target_name,
            processes=closed, verified=True,
        )

    if closed and still_open:
        # Partly gone. Common and benign for multi-process applications: the
        # window is shut and a background helper is taking its time. Said as
        # `unverified` because that is exactly what it is.
        return outcome.unverified(
            "close_app",
            f"{closed} of {closed + still_open} processes closed; the rest are "
            f"still running - {reason}",
            app=app_name, closed=target_name,
        )

    if uncertain:
        return outcome.unverified(
            "close_app",
            reason or "the process termination state could not be confirmed",
            app=app_name, matched=target_name,
        )

    return outcome.failed(
        "close_app", reason or "the application did not close",
        app=app_name, matched=target_name,
    )


def _screen_find(description: str) -> tuple[int, int] | None:
    details = _screen_find_details(description)
    if details is None:
        return None
    raw_x, raw_y, source_size, screen_size, _source = details
    return normalize_screen_point(
        raw_x,
        raw_y,
        source_size=source_size,
        target_size=screen_size,
    )


def _screen_find_details(
    description: str,
) -> tuple[int, int, tuple[int, int], tuple[int, int], str] | None:
    exclusion_reason = foreground_window_exclusion_reason()
    if exclusion_reason is not None:
        print("[ComputerControl] Screen observation blocked by privacy policy.")
        return None

    try:
        _require_pyautogui()
        screen_w, screen_h = map(int, pyautogui.size())
    except Exception as exc:
        print(f"[ComputerControl] Screen dimensions unavailable ({type(exc).__name__})")
        return None
    if screen_w <= 0 or screen_h <= 0:
        return None
    screen_size = (screen_w, screen_h)

    target_words = re.findall(r"[a-z0-9]+", description.casefold())
    if target_words:
        try:
            _app_name, _snapshot, table = _current_element_table({})
            for element in table:
                labels = " ".join(
                    str(element.get(key, "")).casefold()
                    for key in ("name", "role")
                )
                if all(word in labels for word in target_words):
                    rect = element["rect"]
                    center = (
                        rect["x"] + rect["w"] // 2,
                        rect["y"] + rect["h"] // 2,
                    )
                    return (
                        center[0],
                        center[1],
                        screen_size,
                        screen_size,
                        "uia",
                    )
        except (
            AccessibilityBridgeError,
            AttributeError,
            ImportError,
            KeyError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as exc:
            print(
                "[ComputerControl] UIA-first target lookup unavailable "
                f"({type(exc).__name__})"
            )

    api_key = _get_api_key()
    if not api_key:
        print("[ComputerControl] ⚠️ No API key for screen_find")
        return None

    try:
        from google.genai import types as gtypes

        img = pyautogui.screenshot()
        image_w, image_h = map(int, img.size)
        if image_w <= 0 or image_h <= 0:
            return None
        buf   = io.BytesIO()
        img.save(buf, format="PNG")
        image_bytes = buf.getvalue()

        prompt = (
            f"This screenshot is {image_w}×{image_h} pixels. "
            f"Locate the UI element described as: '{description}'. "
            f"Reply with ONLY the center coordinates as: x,y "
            f"If the element is not visible, reply: NOT_FOUND"
        )

        from core import gemini
        response = gemini.call(
            [gtypes.Part.from_bytes(data=image_bytes, mime_type="image/png"), prompt],
            tier=gemini.FAST, timeout_ms=20_000, role="decider",
        )
        if response is None:
            return None

        text = (response.text or "").strip()
        if "NOT_FOUND" in text.upper():
            return None

        match = re.search(r"(\d+)\s*,\s*(\d+)", text)
        if match:
            return (
                int(match.group(1)),
                int(match.group(2)),
                (image_w, image_h),
                screen_size,
                "vision_screenshot",
            )

    except Exception as e:
        print(f"[ComputerControl] ⚠️ screen_find failed: {e}")

    return None


def _snapshot_ref_context(snapshot: dict, ref: str) -> str:
    """Extract only the matched UIA node's descriptive labels from a snapshot."""
    data = snapshot.get("data") if isinstance(snapshot, dict) else None
    labels = {
        "name", "label", "text", "title", "role", "control_type",
        "automation_id", "accessible_name", "description",
    }

    def find(node):
        if isinstance(node, dict):
            node_ref = next(
                (
                    value for key, value in node.items()
                    if key.casefold() in {"ref", "element_ref", "target_ref"}
                ),
                None,
            )
            if node_ref == ref:
                return " ".join(
                    str(value)
                    for key, value in node.items()
                    if key.casefold() in labels and isinstance(value, (str, int))
                )
            for value in node.values():
                match = find(value)
                if match:
                    return match
        elif isinstance(node, list):
            for item in node:
                match = find(item)
                if match:
                    return match
        return ""

    return find(data)


def _computer_control_impl(
    parameters: dict,
    response=None,
    player=None,
    session_memory=None,
    speak=None,
    *,
    dry_run: bool | None = None,
    _confirmation_granted: bool = False,
) -> str:
    """
    Dispatch table for all computer control actions.

    parameters keys (all optional unless noted):
      action        : (required) one of the actions listed below
      text          : text to type or paste
      x, y          : screen coordinates
      button        : 'left' | 'right' (default: left)
      keys          : hotkey string, e.g. 'ctrl+c'
      key           : single key name, e.g. 'enter'
      direction     : 'up' | 'down' | 'left' | 'right'
      amount        : scroll amount (default: 3)
      seconds       : wait duration
      title         : window title fragment for focus_window
      description   : natural-language element description for screen_find/click
      type          : data type for random_data
      field         : memory field name for user_data
      clear_first   : bool, clear field before typing (default: true)
      path          : save path for screenshot (must be inside home dir)

    Actions:
      type          — type text at cursor
      smart_type    — clear field + type (clipboard-backed)
      click         — left click
      double_click  — double left click
      right_click   — right click
      move          — move mouse
      drag          — click-drag between two points
      hotkey        — key combination
      press         — single key
      scroll        — scroll the wheel
      copy          — read clipboard
      paste         — write + paste clipboard
      screenshot    — capture screen (safe path only)
      wait          — sleep N seconds
      clear_field   — select-all + delete
      focus_window  — bring window to foreground
      screen_find   — AI element finder (returns x,y)
      screen_click  — AI element finder + click
      uia_snapshot  — read an app accessibility tree with snapshot-qualified refs
      uia_click     — click a structural ref, then fetch a fresh tree to verify
      uia_type      — type into a structural ref via stdin, then observe again
      random_data   — generate fake form data
      user_data     — pull real data from memory
    """
    global _SKYDIVE_DRY_RUN
    params = parameters or {}
    action = params.get("action", "").lower().strip()
    if _SPECULATIVE_EXECUTION.get() and action not in _READ_ONLY_ACTIONS:
        raise RuntimeError(f"speculative execution cannot dispatch {action or 'an action'}")
    if action in _READ_ONLY_ACTIONS:
        _check_observation_available()
    if dry_run is not None:
        _SKYDIVE_DRY_RUN = bool(dry_run)
    else:
        _SKYDIVE_DRY_RUN = _skydive_dry_run_enabled(params)
    validate_parameter_paths(params)
    if not action:
        return "No action specified for computer_control."

    if player:
        # Terminal, not the HUD: the activity log is for the conversation and
        # for problems, not a receipt for every keystroke. See
        # core/outcome.is_problem().
        print(f"[ComputerControl] {action}")

    logged_params = dict(params)
    if action == "uia_type" and "text" in logged_params:
        logged_params["text"] = "<redacted>"
    print(f"[ComputerControl] ▶ {action}  {logged_params}")

    try:
        expected_outcome = str(params.get("expected_outcome") or "")
        if action in {
            "click", "left_click", "double_click", "right_click",
            "type", "smart_type", "paste", "clear_field",
        }:
            return outcome.failed(
                "computer_control",
                "this input is not grounded to an observed target; use screen_click for an observed screen element or uia_click/uia_type with a fresh snapshot-qualified ref",
                operation=action,
                verified=False,
                grounding_required=True,
            )

        target_context = ""
        if action in {"uia_click", "uia_type"}:
            try:
                snapshot = accessibility_snapshot(
                    params.get("app_name", ""),
                    window_id=params.get("window_id"),
                )
                target_context = _snapshot_ref_context(
                    snapshot, str(params.get("ref", "")),
                )
            except Exception:
                target_context = ""
        elif action == "click_element":
            try:
                _app_name, _snapshot, table = _current_element_table(params)
                element = next(
                    (
                        item for item in table
                        if item["id"] == str(params.get("id", params.get("element_id", "")))
                    ),
                    None,
                )
                if element:
                    target_context = " ".join(
                        part for part in (element["role"], element["name"], element["value"])
                        if part
                    )
            except Exception:
                target_context = ""
        intent = " ".join(
            str(value)
            for value in (
                params.get("description"),
                params.get("expected_outcome"),
                params.get("intent"),
                target_context,
            )
            if value
        )
        shortcut_requires_confirmation = is_destructive_shortcut(
            "hotkey" if action == "hotkey" else "press_key",
            {"keys": params.get("keys")} if action == "hotkey"
            else {"key": params.get("key", "")},
        )
        if (
            not _confirmation_granted
            and action in {
                "screen_click", "uia_click", "uia_type", "click_element",
                "hotkey", "press",
            }
            and (
                has_consequential_intent(intent)
                or shortcut_requires_confirmation
            )
        ):
            target = intent or str(params.get("keys") or params.get("key") or action)

            def execute_after_confirmation() -> str:
                begin_abortable_task()
                try:
                    return _computer_control_impl(
                        params,
                        response=response,
                        player=player,
                        session_memory=session_memory,
                        speak=speak,
                        dry_run=_skydive_dry_run_enabled(params),
                        _confirmation_granted=True,
                    )
                finally:
                    end_abortable_task()

            pending = confirm.request(
                key=f"computer-{action}",
                title=f"Confirm {action.replace('_', ' ')}",
                detail=f"Target or intent: {target[:240]}",
                run=execute_after_confirmation,
            )
            if pending.startswith("[CONFIRMATION_PENDING]"):
                return pending
            return outcome.failed(
                "computer_control",
                pending,
                operation=action,
                verified=False,
            )

        if action == "point_at":
            return _point_at(params, player)

        if action == "parse_commands":
            command_text = params.get("commands", params.get("text", ""))
            width = params.get("screen_width")
            height = params.get("screen_height")
            if width is None or height is None:
                width, height = pyautogui.size()
            parser = LineParser(int(width), int(height), platform_name=_get_os())
            try:
                parsed = [item.as_dict() for item in parser.parse(command_text)]
            except LineParseError as exc:
                return json.dumps({
                    "success": False,
                    "status": "rejected",
                    "reason": str(exc),
                })
            return json.dumps({
                "success": True,
                "status": "parsed",
                "commands": parsed,
            }, ensure_ascii=False)

        if action == "click_element":
            return _click_element(params, player=player, speak=speak)

        if action == "type":
            return _run_visual_action(
                action, lambda: _type(params.get("text", "")),
                expected_outcome=expected_outcome, player=player, speak=speak,
            )

        if action == "smart_type":
            return _run_visual_action(
                action,
                lambda: _smart_type(
                    params.get("text", ""),
                    clear_first=params.get("clear_first", True),
                ),
                expected_outcome=expected_outcome, player=player, speak=speak,
                retry_safe=params.get("clear_first", True) is True,
            )

        if action in ("click", "left_click"):
            _preclick_highlight(
                params,
                player,
                params.get("x"),
                params.get("y"),
            )
            return _run_visual_action(
                action, lambda: _click(params.get("x"), params.get("y"), "left", 1),
                expected_outcome=expected_outcome, player=player, speak=speak,
            )

        if action == "double_click":
            _preclick_highlight(
                params,
                player,
                params.get("x"),
                params.get("y"),
            )
            return _run_visual_action(
                action, lambda: _click(params.get("x"), params.get("y"), "left", 2),
                expected_outcome=expected_outcome, player=player, speak=speak,
            )

        if action == "right_click":
            _preclick_highlight(
                params,
                player,
                params.get("x"),
                params.get("y"),
            )
            return _run_visual_action(
                action, lambda: _click(params.get("x"), params.get("y"), "right", 1),
                expected_outcome=expected_outcome, player=player, speak=speak,
            )

        if action == "move":
            return _run_visual_action(
                action,
                lambda: _move(int(params.get("x", 0)), int(params.get("y", 0))),
                expected_outcome=expected_outcome, player=player, speak=speak,
            )

        if action == "drag":
            return _run_visual_action(
                action,
                lambda: _drag(
                    int(params.get("x1", 0)), int(params.get("y1", 0)),
                    int(params.get("x2", 0)), int(params.get("y2", 0)),
                ),
                expected_outcome=expected_outcome, player=player, speak=speak,
            )

        if action == "hotkey":
            raw  = params.get("keys", "")
            keys = [k.strip() for k in raw.split("+")] if isinstance(raw, str) else raw
            return _run_visual_action(
                action, lambda: _hotkey(*keys),
                expected_outcome=expected_outcome, player=player, speak=speak,
            )

        if action == "press":
            return _run_visual_action(
                action, lambda: _press(params.get("key", "enter")),
                expected_outcome=expected_outcome, player=player, speak=speak,
            )

        if action == "scroll":
            direction = params.get("direction", "down")
            amount = int(params.get("amount", 3))

            def execute_scroll() -> str:
                result = _scroll(direction=direction, amount=amount)
                _record_scroll(direction, amount)
                return result

            return _run_visual_action(
                action,
                execute_scroll,
                expected_outcome=expected_outcome, player=player, speak=speak,
            )

        if action == "copy":
            return _clipboard_get()

        if action == "paste":
            return _run_visual_action(
                action, lambda: _clipboard_paste(params.get("text", "")),
                expected_outcome=expected_outcome, player=player, speak=speak,
            )

        if action == "screenshot":
            return _screenshot(params.get("path"))

        if action == "uia_snapshot":
            _app_name, result, table = _current_element_table(params)
            if table and isinstance(result, dict):
                result = dict(result)
                result["element_table"] = table
            return json.dumps(result, ensure_ascii=False)

        if action == "uia_click":
            return _run_visual_action(
                action,
                lambda: json.dumps(
                    accessibility_click(
                        params.get("app_name", ""),
                        params.get("ref", ""),
                        window_id=params.get("window_id"),
                    ),
                    ensure_ascii=False,
                ),
                expected_outcome=expected_outcome,
                player=player,
                speak=speak,
                preserve_json=True,
            )

        if action == "uia_type":
            return _run_visual_action(
                action,
                lambda: json.dumps(
                    accessibility_type(
                        params.get("app_name", ""),
                        params.get("ref", ""),
                        params.get("text", ""),
                        window_id=params.get("window_id"),
                    ),
                    ensure_ascii=False,
                ),
                expected_outcome=expected_outcome,
                player=player,
                speak=speak,
                preserve_json=True,
            )

        if action == "screen_find":
            coords = _screen_find(params.get("description", ""))
            return f"{coords[0]},{coords[1]}" if coords else "NOT_FOUND"

        if action == "screen_click":
            desc   = params.get("description", "")
            reflex = try_instant_reflex(
                desc,
                has_ref_target=bool(params.get("ref_id") or params.get("ref")),
                expected_outcome=expected_outcome or str(desc),
                player=player,
                speak=speak,
            )
            if reflex is not None:
                return reflex
            details = _screen_find_details(desc)
            if not details:
                return f"Element not found on screen: '{desc}'"
            raw_x, raw_y, source_size, screen_size, source = details
            mapped = normalize_screen_point(
                raw_x,
                raw_y,
                source_size=source_size,
                target_size=screen_size,
            )
            if mapped is None:
                return outcome.unverified(
                    "computer_control",
                    "the target coordinates could not be mapped to screen pixels",
                    operation="screen_click",
                    verified=False,
                    source=source,
                )
            mapped_x, mapped_y = mapped
            print(
                "[ComputerControl] screen_click coordinates "
                f"(raw_x={raw_x}, raw_y={raw_y}, mapped_x={mapped_x}, "
                f"mapped_y={mapped_y}, screen_w={screen_size[0]}, "
                f"screen_h={screen_size[1]}, source={source})"
            )
            _preclick_highlight(
                params,
                player,
                mapped_x,
                mapped_y,
                default_label=desc,
            )
            if abort_event.wait(0.2):
                raise_if_aborted()
            return _run_visual_action(
                "screen_click",
                lambda: _click(x=mapped_x, y=mapped_y),
                expected_outcome=expected_outcome or desc,
                player=player,
                speak=speak,
                target_to_dismiss=str(desc),
            )

        if action == "wait":
            secs = float(params.get("seconds", 1.0))
            secs = min(secs, 30.0)
            if abort_event.wait(secs):
                raise_if_aborted()
            return f"Waited {secs}s"

        if action == "clear_field":
            return _run_visual_action(
                action, _clear_field,
                expected_outcome=expected_outcome, player=player, speak=speak,
            )

        if action == "focus_window":
            return _focus_window(params.get("title", ""))

        if action in ("close_app", "close_application", "quit_app"):
            return _close_app(
                params.get("app_name") or params.get("text") or "",
                confirmed_index=params.get("confirmed"),
            )

        if action == "random_data":
            dt     = params.get("type", "name")
            result = _random_data(dt)
            print(f"[ComputerControl] 🎲 random {dt} → {result}")
            return result

        if action == "user_data":
            field   = params.get("field", "name")
            profile = _user_profile()
            value   = profile.get(field, "")
            if not value:
                value = _random_data(field)
                print(f"[ComputerControl] ⚠️ No '{field}' in memory, using random: {value}")
            return value

        return f"Unknown action: '{action}'"

    except Exception as e:
        print(f"[ComputerControl] ❌ {action}: {e}")
        if isinstance(e, VisualActionAborted):
            return json.dumps({
                "success": False,
                "status": "aborted",
                "verified": False,
                "aborted": True,
                "reason": str(e),
            })
        return f"computer_control '{action}' failed: {e}"


def computer_control(
    parameters: dict,
    response=None,
    player=None,
    session_memory=None,
    speak=None,
    dry_run: bool | None = None,
) -> str:
    """Run one user-requested computer task with a shared abort controller."""
    if _SPECULATIVE_EXECUTION.get():
        action = str((parameters or {}).get("action", "")).strip().lower()
        if action not in _READ_ONLY_ACTIONS:
            raise RuntimeError(f"speculative execution cannot dispatch {action or 'an action'}")
    global _SKYDIVE_DRY_RUN
    if dry_run is not None:
        _SKYDIVE_DRY_RUN = bool(dry_run)
    else:
        _SKYDIVE_DRY_RUN = _skydive_dry_run_enabled(parameters)
    event = begin_abortable_task()
    try:
        raise_if_aborted(event)
        return _computer_control_impl(
            parameters,
            response=response,
            player=player,
            session_memory=session_memory,
            speak=speak,
            dry_run=_SKYDIVE_DRY_RUN,
        )
    except VisualActionAborted as exc:
        return json.dumps({
            "success": False,
            "status": "aborted",
            "verified": False,
            "aborted": True,
            "reason": str(exc),
        })
    finally:
        end_abortable_task()


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "computer_control",
    "description": (
        "When the user explicitly asks you to interact with this computer's "
        "screen, use this tool to click, type, press keys, scroll, or move the "
        "mouse; do not claim you lack keyboard or mouse access when this tool "
        "is available. Ground each click or text entry in fresh UIA/screen "
        "evidence. Prefer uia_snapshot followed by uia_click/uia_type with a "
        "fresh snapshot-qualified ref; otherwise use screen_click with a "
        "described visible target, never guessed coordinates or implicit focus. "
        "Input actions are visually verified and must not be replayed after an "
        "uncertain result. Consequential targets and destructive shortcuts "
        "require explicit HUD confirmation. Respect policy and confirmation responses. "
        "Also supports screenshots, find elements on screen, and CLOSE an "
        "application. Use point_at to show a click-through pointer without "
        "clicking; guide_requested with clicked=false is an intentional "
        "visual-only request, with verification=not_applicable. An unavailable "
        "or failed status means no guide was requested. highlight_before_click "
        "is an optional visual guide only. "
        "After a structural action, inspect its returned fresh snapshot; "
        "STALE_REF or AMBIGUOUS_TARGET requires selecting a new ref, not retrying. "
        "Use action='close_app' with 'app_name' whenever the user asks to "
        "close, quit or exit a program - 'close Spotify', 'quit Chrome'. "
        "Always name the application in 'app_name'; there is no action that "
        "closes 'whatever is in front', because that is usually the assistant. "
        "To OPEN an application use the open_app tool instead. "
        "Read the status the tool returns: 'done' means it was confirmed, "
        "'unverified' means it was requested and could NOT be confirmed - say "
        "so rather than claiming success - and 'ask' means nothing was done "
        "and the question must go to the user first."
    ),
    # Used in place of `description` only when a small model is on a tool
    # budget - Gemini still gets the full text. See providers/schema.py.
    "brief": (
        "Controls the computer: prefer uia_snapshot/uia_click/uia_type with fresh refs for accessible apps; also type, click, hotkeys, screenshots, and close named apps."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "type | smart_type | point_at | click | double_click | right_click | click_element | parse_commands | hotkey | press | scroll | move | copy | paste | screenshot | wait | clear_field | focus_window | close_app | screen_find | screen_click | uia_snapshot | uia_click | uia_type | random_data | user_data"
            },
            "app_name": {
                "type": "STRING",
                "description": (
                    "For close_app: the app to close. For uia_snapshot/uia_click/"
                    "uia_type/click_element: the desktop app name used by agent-desktop; "
                    "click_element defaults to the foreground app when omitted."
                )
            },
            "id": {
                "type": "STRING",
                "description": "Element id from the element_table in a fresh uia_snapshot result.",
            },
            "element_id": {
                "type": "STRING",
                "description": "Alias for id from the current accessibility element_table.",
            },
            "ref": {
                "type": "STRING",
                "description": (
                    "Snapshot-qualified accessibility ref from uia_snapshot, "
                    "for example @s8f3k2p9:e8. Never reuse after a stale-ref error."
                )
            },
            "window_id": {
                "type": "STRING",
                "description": (
                    "Optional exact window id from the structural snapshot; "
                    "use to disambiguate multiple windows."
                )
            },
            "confirmed": {
                "type": "BOOLEAN",
                "description": (
                    "For close_app: set true only after the tool asked which "
                    "application was meant AND the user answered. Pass their "
                    "answer in 'app_name'."
                )
            },
            "text": {
                "type": "STRING",
                "description": "Text to type or paste"
            },
            "commands": {
                "type": "STRING",
                "description": "Newline-separated command lines for parse_commands; parsing validates but does not execute them.",
            },
            "screen_width": {
                "type": "INTEGER",
                "description": "Optional frame width for parse_commands; otherwise read from the current screen.",
            },
            "screen_height": {
                "type": "INTEGER",
                "description": "Optional frame height for parse_commands; otherwise read from the current screen.",
            },
            "x": {
                "type": "INTEGER",
                "description": "X coordinate"
            },
            "y": {
                "type": "INTEGER",
                "description": "Y coordinate"
            },
            "label": {
                "type": "STRING",
                "description": "Optional short label shown with point_at"
            },
            "duration_ms": {
                "type": "INTEGER",
                "description": "point_at overlay duration in milliseconds (100–10000; default: 1600)"
            },
            "highlight_before_click": {
                "type": "BOOLEAN",
                "description": "When true, briefly show a click-through ring at explicit click coordinates before acting"
            },
            "highlight_label": {
                "type": "STRING",
                "description": "Optional short label for the pre-click highlight"
            },
            "keys": {
                "type": "STRING",
                "description": "Key combination e.g. 'ctrl+c'"
            },
            "key": {
                "type": "STRING",
                "description": "Single key e.g. 'enter'"
            },
            "direction": {
                "type": "STRING",
                "description": "up | down | left | right"
            },
            "amount": {
                "type": "INTEGER",
                "description": "Scroll amount (default: 3)"
            },
            "seconds": {
                "type": "NUMBER",
                "description": "Seconds to wait"
            },
            "title": {
                "type": "STRING",
                "description": "Window title for focus_window"
            },
            "description": {
                "type": "STRING",
                "description": (
                    "Element description for screen_find/screen_click or the "
                    "named UI target for point_at"
                )
            },
            "target": {
                "type": "STRING",
                "description": "Named UI target for point_at when x/y are omitted"
            },
            "expected_outcome": {
                "type": "STRING",
                "description": (
                    "Optional exact visible text expected after a click/type/scroll "
                    "action; verification stays local."
                )
            },
            "intent": {
                "type": "STRING",
                "description": "User-requested purpose, used to identify consequential actions requiring confirmation"
            },
            "type": {
                "type": "STRING",
                "description": "Data type for random_data"
            },
            "field": {
                "type": "STRING",
                "description": "Field for user_data: name|email|city"
            },
            "clear_first": {
                "type": "BOOLEAN",
                "description": "Clear field before typing (default: true)"
            },
            "path": {
                "type": "STRING",
                "description": "Save path for screenshot"
            }
        },
        "required": [
            "action"
        ]
    },
    "handler": computer_control,
}
