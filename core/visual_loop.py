"""Private, local screenshot capture and bounded desktop-action verification."""

from __future__ import annotations

import base64
import json
import os
import re
import tempfile
import threading
import time
import weakref
from collections import OrderedDict, deque
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from core.privacy import scrub_sensitive_text, scrub_window_title
from core.window_oracle import WindowOracle

_RENDER_WAIT_SECONDS = 0.25
_VERIFY_ATTEMPTS = 3
_PIXEL_CHANGE_THRESHOLD = 0.012
_MODAL_TITLE_MARKERS = ("error", "warning", "not responding", "unexpected")
_MODAL_TEXT_MARKERS = (
    "application error",
    "access denied",
    "not responding",
    "unexpected error",
    "something went wrong",
    "fatal error",
)
_VERIFY_VISUAL_TRANSITION = None
abort_event = threading.Event()
paused_event = threading.Event()
_ABORT_STATE_LOCK = threading.Lock()
_ACTIVE_EXECUTIONS = 0
_ABORT_CALLBACKS: dict[int, Callable[[], None]] = {}
_NEXT_ABORT_CALLBACK_ID = 0
_ESC_LOCK = threading.Lock()
_ESC_PRESS_TIMES: list[float] = []
_ESC_MONITOR_STOP = threading.Event()
_ESC_MONITOR_THREAD: threading.Thread | None = None
_WINDOW_ORACLE = WindowOracle()
_VISUAL_LOOPS: weakref.WeakSet = weakref.WeakSet()
_FRAME_BUFFER_LOCK = threading.Lock()
_SESSION_EXCLUDE_APPS: tuple[str, ...] = ()
_FRAME_RING_BUFFERS: weakref.WeakSet = weakref.WeakSet()
_APP_MEMORY_STORES: weakref.WeakSet = weakref.WeakSet()
_DEFAULT_EXCLUDE_APPS = (
    "1password",
    "bitwarden",
    "keepass",
    "incognito",
    "inprivate",
    "bank",
)


class EphemeralFrameBuffer:
    """Bounded in-memory ring for short-lived encoded frames."""

    def __init__(self, max_items: int = 4) -> None:
        self._frames: deque[bytes] = deque(maxlen=max(1, int(max_items)))
        self._lock = threading.Lock()
        with _FRAME_BUFFER_LOCK:
            _FRAME_RING_BUFFERS.add(self)

    def append(self, frame: bytes) -> None:
        if not isinstance(frame, bytes):
            raise TypeError("ephemeral frame buffers accept bytes only")
        with self._lock:
            self._frames.append(frame)

    def snapshot(self) -> tuple[bytes, ...]:
        with self._lock:
            return tuple(self._frames)

    def clear(self) -> None:
        with self._lock:
            self._frames.clear()


class PerAppMemoryStore:
    """Persist bounded, scrubbed notes and expose only the active app's notes."""

    _CATEGORIES = frozenset({"shortcuts", "quirks", "layout_hints"})

    def __init__(
        self,
        path: str | os.PathLike[str] | None = None,
        *,
        max_apps: int = 32,
        max_items_per_category: int = 16,
    ) -> None:
        if path is None:
            from core.durable_memory import default_state_dir

            path = default_state_dir() / "per-app-memory-v1.json"
        self.path = Path(path)
        self.max_apps = max(1, int(max_apps))
        self.max_items_per_category = max(1, int(max_items_per_category))
        self._entries: OrderedDict[tuple[str, str], dict[str, list[str]]] = OrderedDict()
        self._active_key: tuple[str, str] | None = None
        self._active_notes: dict[str, list[str]] = {}
        self._lock = threading.RLock()
        with _FRAME_BUFFER_LOCK:
            _APP_MEMORY_STORES.add(self)

    @staticmethod
    def _key(process_name: str, window_title: str) -> tuple[str, str]:
        process = (scrub_sensitive_text(process_name, 120) or "").strip().casefold()
        title = (scrub_window_title(window_title, 200) or "").strip().casefold()
        if not process or not title:
            raise ValueError("per-app memory requires a process name and window title")
        return process, title

    def _load(self) -> OrderedDict[tuple[str, str], dict[str, list[str]]]:
        if not self.path.is_file():
            return OrderedDict()
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        rows = payload.get("entries", []) if isinstance(payload, dict) else []
        if not isinstance(rows, list):
            raise ValueError("per-app memory file has an invalid entries list")
        loaded: OrderedDict[tuple[str, str], dict[str, list[str]]] = OrderedDict()
        for row in rows[-self.max_apps:]:
            if not isinstance(row, dict):
                continue
            try:
                key = self._key(row["process_name"], row["window_title_pattern"])
            except (KeyError, TypeError, ValueError):
                continue
            notes = row.get("notes")
            if not isinstance(notes, dict):
                continue
            clean_notes: dict[str, list[str]] = {}
            for category in self._CATEGORIES:
                values = notes.get(category, [])
                if not isinstance(values, list):
                    continue
                clean_values = [
                    scrub_sensitive_text(value, 240) or ""
                    for value in values
                    if isinstance(value, str) and value.strip()
                ]
                clean_notes[category] = clean_values[-self.max_items_per_category:]
            loaded[key] = clean_notes
        return loaded

    def activate(self, process_name: str, window_title: str) -> dict[str, list[str]]:
        key = self._key(process_name, window_title)
        with self._lock:
            stored = self._load()
            notes = stored.get(key)
            self._entries = OrderedDict()
            if notes is not None:
                self._entries[key] = deepcopy(notes)
            self._active_key = key
            self._active_notes = deepcopy(notes or {
                category: [] for category in self._CATEGORIES
            })
            return deepcopy(self._active_notes)

    def remember(self, category: str, value: str) -> None:
        if category not in self._CATEGORIES:
            raise ValueError(f"unsupported per-app memory category: {category}")
        safe_value = scrub_sensitive_text(value, 240)
        if not safe_value:
            return
        with self._lock:
            if self._active_key is None:
                raise RuntimeError("activate an app before storing per-app memory")
            notes = self._active_notes.setdefault(category, [])
            notes.append(safe_value)
            del notes[:-self.max_items_per_category]
            self._entries[self._active_key] = deepcopy(self._active_notes)
            self._entries.move_to_end(self._active_key)
            while len(self._entries) > self.max_apps:
                self._entries.popitem(last=False)
            self.flush()

    def active_notes(self) -> dict[str, list[str]]:
        with self._lock:
            return deepcopy(self._active_notes)

    def flush(self) -> None:
        with self._lock:
            stored = self._load()
            if self._active_key is not None:
                stored.pop(self._active_key, None)
                stored[self._active_key] = deepcopy(self._active_notes)
            while len(stored) > self.max_apps:
                stored.popitem(last=False)
            rows = [
                {
                    "process_name": process,
                    "window_title_pattern": title,
                    "notes": notes,
                }
                for (process, title), notes in stored.items()
            ]
            payload = json.dumps({"version": 1, "entries": rows}, ensure_ascii=True)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(self.path.suffix + ".tmp")
            temporary.write_text(payload, encoding="utf-8")
            temporary.replace(self.path)

    def clear_active(self) -> None:
        with self._lock:
            self._active_key = None
            self._active_notes = {}
            self._entries.clear()


_CAPTURE_FRAME_RING = EphemeralFrameBuffer()
_PER_APP_MEMORY = PerAppMemoryStore()


def configure_capture_privacy(
    exclude_apps: tuple[str, ...] | list[str] | None = None,
) -> None:
    """Set process/session exclusions in addition to environment deny-lists."""
    global _SESSION_EXCLUDE_APPS
    values = tuple(
        str(term).strip().casefold()
        for term in (exclude_apps or ())
        if str(term).strip()
    )
    _SESSION_EXCLUDE_APPS = tuple(dict.fromkeys(values))


def active_per_app_memory() -> dict[str, list[str]]:
    """Return a copy of notes for the currently active app only."""
    return _PER_APP_MEMORY.active_notes()


def remember_active_app_note(category: str, value: str) -> None:
    """Store a scrubbed shortcut, quirk, or layout hint for the active app."""
    _PER_APP_MEMORY.remember(category, value)


class ExcludedWindowCapture(RuntimeError):
    """Raised before capture when the foreground window is privacy-excluded."""


class VisualActionAborted(RuntimeError):
    """Raised when a user requests an immediate stop during computer control."""


def begin_abortable_task() -> threading.Event:
    """Reset cancellation only when a new top-level computer task starts."""
    global _ACTIVE_EXECUTIONS
    with _ABORT_STATE_LOCK:
        if _ACTIVE_EXECUTIONS == 0:
            abort_event.clear()
            paused_event.clear()
            with _ESC_LOCK:
                _ESC_PRESS_TIMES = []
        _ACTIVE_EXECUTIONS += 1
    _start_escape_monitor()
    return abort_event


def end_abortable_task() -> None:
    global _ACTIVE_EXECUTIONS
    with _ABORT_STATE_LOCK:
        _ACTIVE_EXECUTIONS = max(0, _ACTIVE_EXECUTIONS - 1)
        if _ACTIVE_EXECUTIONS == 0:
            abort_event.clear()
            paused_event.clear()
    if _ACTIVE_EXECUTIONS == 0:
        _stop_escape_monitor()


def request_pause() -> bool:
    """Pause active visual execution until resume() is called."""
    with _ABORT_STATE_LOCK:
        active = _ACTIVE_EXECUTIONS > 0
    if active:
        paused_event.set()
    return active


def resume() -> bool:
    """Clear the visual execution pause state."""
    paused_event.clear()
    live_gate = globals().get("_LIVE_FRAME_GATE")
    if live_gate is not None:
        live_gate._force_next_frame = True
    return True


def record_escape_press(*, now: float | None = None) -> bool:
    """Record Esc and trigger abort only for two presses within one second."""
    global _ESC_PRESS_TIMES
    timestamp = time.monotonic() if now is None else float(now)
    with _ESC_LOCK:
        recent = [value for value in _ESC_PRESS_TIMES if timestamp - value <= 1.0]
        recent.append(timestamp)
        _ESC_PRESS_TIMES = recent[-2:]
        double_esc = len(_ESC_PRESS_TIMES) >= 2
    if double_esc:
        abort_event.set()
        paused_event.clear()
    return double_esc


def _escape_monitor_loop() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        vk_escape = 0x1B
        escape_down = False
        while not _ESC_MONITOR_STOP.is_set():
            is_down = bool(ctypes.windll.user32.GetAsyncKeyState(vk_escape) & 0x8000)
            if is_down and not escape_down:
                record_escape_press()
            escape_down = is_down
            time.sleep(0.02)
    except Exception:
        return


def _start_escape_monitor() -> None:
    global _ESC_MONITOR_THREAD
    if os.name != "nt" or (_ESC_MONITOR_THREAD and _ESC_MONITOR_THREAD.is_alive()):
        return
    _ESC_MONITOR_STOP.clear()
    _ESC_MONITOR_THREAD = threading.Thread(
        target=_escape_monitor_loop,
        name="skydive-double-esc",
        daemon=True,
    )
    _ESC_MONITOR_THREAD.start()


def _stop_escape_monitor() -> None:
    _ESC_MONITOR_STOP.set()


def request_abort() -> bool:
    """Set the stop event and return whether a visual task was active."""
    with _ABORT_STATE_LOCK:
        active = _ACTIVE_EXECUTIONS > 0
        notify = active and not abort_event.is_set()
        if active:
            abort_event.set()
            paused_event.clear()
        callbacks = tuple(_ABORT_CALLBACKS.values()) if notify else ()
    for callback in callbacks:
        try:
            callback()
        except Exception as exc:
            print(f"[VisualLoop] Abort callback failed: {type(exc).__name__}")
    return active


def register_abort_callback(callback: Callable[[], None]) -> int:
    """Register a lightweight callback for active-task cancellation."""
    if not callable(callback):
        raise TypeError("abort callback must be callable")
    global _NEXT_ABORT_CALLBACK_ID
    with _ABORT_STATE_LOCK:
        _NEXT_ABORT_CALLBACK_ID += 1
        token = _NEXT_ABORT_CALLBACK_ID
        _ABORT_CALLBACKS[token] = callback
    return token


def unregister_abort_callback(token: int) -> None:
    with _ABORT_STATE_LOCK:
        _ABORT_CALLBACKS.pop(token, None)


def request_abort_from_transcript(text: str) -> bool:
    """Abort only for an explicit stop/takeover utterance during active control."""
    normalized = " ".join(re.sub(r"[^a-z0-9]+", " ", str(text).casefold()).split())
    if normalized not in {
        "stop",
        "stop it",
        "stop now",
        "please stop",
        "please stop now",
        "jarvis stop",
        "jarvis stop now",
        "take over",
        "takeover",
        "please take over",
        "jarvis take over",
    }:
        return False
    if abort_event.is_set():
        return False
    return request_abort()


def is_abort_requested() -> bool:
    return abort_event.is_set()


def raise_if_aborted(event: threading.Event | None = None) -> None:
    if (event or abort_event).is_set():
        raise VisualActionAborted("computer action aborted by user")


def _abortable_wait(
    seconds: float,
    *,
    event: threading.Event,
    wait: Callable[[float], None],
) -> bool:
    if event.is_set():
        return False
    duration = max(0.0, float(seconds))
    if wait is time.sleep:
        return not event.wait(duration)
    wait(duration)
    return not event.is_set()


@dataclass(frozen=True)
class VisualSnapshot:
    image: Any
    encoded: str
    text: str
    title: str


@dataclass(frozen=True)
class VisualExecutionResult:
    action_result: str
    verified: bool
    attempts: int
    modal_detected: bool
    reason: str
    aborted: bool = False
    metadata: dict[str, Any] | None = None


@dataclass(frozen=True)
class VisualStep:
    name: str
    action: Callable[[], str]
    expected_outcome: str = ""


@dataclass(frozen=True)
class VisualSequenceResult:
    steps: tuple[VisualExecutionResult, ...]
    completed_steps: int
    verified: bool
    aborted: bool
    reason: str


def _capture_image() -> Any:
    from PIL import ImageGrab

    try:
        return ImageGrab.grab()
    except Exception:
        import pyautogui

        return pyautogui.screenshot()


def _frame_thumbnail(image: Any, size: tuple[int, int] = (32, 32)) -> bytes:
    """Create a small grayscale thumbnail for local frame-diff checks only."""
    try:
        if hasattr(image, "copy"):
            from PIL import Image
            compact = image.convert("L").resize(size, Image.Resampling.BILINEAR)
        else:
            from PIL import Image
            from io import BytesIO

            raw = bytes(image) if isinstance(image, (bytes, bytearray, memoryview)) else None
            if raw:
                try:
                    compact = Image.open(BytesIO(raw)).convert("L").resize(
                        size,
                        Image.Resampling.BILINEAR,
                    )
                except Exception:
                    compact = Image.frombytes("L", size, raw, "raw")
            else:
                return b""
        encoded = compact.tobytes()
        try:
            compact.close()
        except Exception:
            pass
        return encoded
    except Exception:
        return b""


def _frame_diff(left: bytes | None, right: bytes | None) -> float:
    if not left or not right:
        return 1.0
    length = min(len(left), len(right))
    if length == 0:
        return 1.0
    difference = sum(abs(left[index] - right[index]) for index in range(length))
    return difference / (255.0 * length)


def _image_text(image: Any) -> str:
    try:
        import pytesseract
    except ImportError:
        return ""
    try:
        resized = image.copy()
        resized.thumbnail((1600, 1600))
        return str(pytesseract.image_to_string(resized, timeout=2) or "")
    except Exception:
        return ""


def _active_title() -> str:
    try:
        from core.visual_assertion import _active_window_title

        return scrub_window_title(_active_window_title()) or ""
    except Exception:
        return ""


def _private_mode_enabled() -> bool:
    return os.environ.get("JARVIS_PRIVATE_MODE", "").strip().casefold() in {
        "1", "true", "yes", "on",
    }


def _exclude_apps() -> tuple[str, ...]:
    configured = os.environ.get("JARVIS_EXCLUDE_APPS", "").strip()
    values = [term.strip().casefold() for term in configured.split(",") if term.strip()]
    values.extend(_SESSION_EXCLUDE_APPS)
    values.extend(str(term).casefold() for term in _DEFAULT_EXCLUDE_APPS)
    return tuple(dict.fromkeys(values))


def foreground_window_exclusion_reason(
    exclude_apps: tuple[str, ...] | list[str] | None = None,
) -> str | None:
    """Return a privacy-block reason, failing closed when the foreground is unknown."""
    if _private_mode_enabled():
        return "private mode is enabled"

    terms = list(_exclude_apps())
    if exclude_apps is not None:
        terms.extend(str(term).strip().casefold() for term in exclude_apps if str(term).strip())
    terms = list(dict.fromkeys(term for term in terms if term))
    try:
        record = _WINDOW_ORACLE.foreground_window()
        if record is None:
            return "foreground window could not be determined"
        title = str(getattr(record, "title", "") or "").strip()
        process_name = str(getattr(record, "process_name", "") or "").strip()
    except Exception as exc:
        return f"foreground window lookup failed ({type(exc).__name__})"
    if not title and not process_name:
        return "foreground application could not be determined"
    haystack = f"{title} {process_name}".casefold()
    matched = next((term for term in terms if term in haystack), None)
    if matched:
        return f"active window matches excluded app {matched!r}"
    return None


def _foreground_window_is_excluded(
    exclude_apps: tuple[str, ...] | list[str] | None = None,
) -> bool:
    return foreground_window_exclusion_reason(exclude_apps) is not None


def clear_privacy_buffers() -> None:
    """Drop every active frame and per-app cache without deleting persisted notes."""
    with _FRAME_BUFFER_LOCK:
        loops = tuple(_VISUAL_LOOPS)
        rings = tuple(_FRAME_RING_BUFFERS)
        stores = tuple(_APP_MEMORY_STORES)
    for loop in loops:
        loop.clear_frame_buffers()
    for ring in rings:
        ring.clear()
    for store in stores:
        store.clear_active()


def _capture_snapshot(path: Path) -> VisualSnapshot:
    exclusion_reason = foreground_window_exclusion_reason()
    if exclusion_reason is not None:
        clear_privacy_buffers()
        print("[Skydive][PRIVACY] Excluded window skipped")
        raise ExcludedWindowCapture(exclusion_reason)
    record = _WINDOW_ORACLE.foreground_window()
    if record is None:
        clear_privacy_buffers()
        raise ExcludedWindowCapture("foreground window could not be determined")
    process_name = str(getattr(record, "process_name", "") or "")
    window_title = str(getattr(record, "title", "") or "")
    if process_name and window_title:
        _PER_APP_MEMORY.activate(process_name, window_title)
    image = _capture_image()
    compact = None
    transferred = False
    try:
        compact = image.copy()
        try:
            image.close()
        except Exception:
            pass
        compact.thumbnail((1280, 800))
        converted = compact.convert("RGB")
        if converted is not compact:
            previous = compact
            compact = converted
            try:
                previous.close()
            except Exception:
                pass
        from io import BytesIO

        jpeg_buffer = BytesIO()
        compact.save(jpeg_buffer, format="JPEG", quality=60, optimize=True)
        jpeg = jpeg_buffer.getvalue()
        jpeg_buffer.close()
        _CAPTURE_FRAME_RING.append(jpeg)
        encoded = base64.b64encode(jpeg).decode("ascii")
        snapshot = VisualSnapshot(
            image=compact,
            encoded=encoded,
            text=_image_text(compact),
            title=_active_title(),
        )
        transferred = True
        return snapshot
    finally:
        try:
            image.close()
        except Exception:
            pass
        if compact is not None and not transferred:
            try:
                compact.close()
            except Exception:
                pass


def _has_modal(snapshot: VisualSnapshot) -> bool:
    title = " ".join(snapshot.title.casefold().split())
    text = " ".join(snapshot.text.casefold().split())
    return (
        any(marker in title for marker in _MODAL_TITLE_MARKERS)
        or any(marker in text for marker in _MODAL_TEXT_MARKERS)
        or bool(re.search(r"\b(error|warning)\s+(dialog|message)\b", text))
    )


def _assert_transition(before: Any, after: Any, expected_outcome: str) -> dict[str, Any]:
    global _VERIFY_VISUAL_TRANSITION
    if _VERIFY_VISUAL_TRANSITION is None:
        from core.visual_assertion import verify_visual_transition

        _VERIFY_VISUAL_TRANSITION = verify_visual_transition
    return _VERIFY_VISUAL_TRANSITION(before, after, expected_outcome)


def _target_dismissal_evidence(
    before: VisualSnapshot,
    after: VisualSnapshot,
    target: str,
) -> dict[str, Any]:
    normalized_target = " ".join(str(target).casefold().split())
    before_text = " ".join(
        f"{before.text} {before.title}".casefold().split()
    )
    after_text = " ".join(
        f"{after.text} {after.title}".casefold().split()
    )
    was_visible = bool(normalized_target and normalized_target in before_text)
    remains_visible = bool(normalized_target and normalized_target in after_text)
    verified = was_visible and not remains_visible
    return {
        "verified": verified,
        "reason": (
            "target text was visible before the click and absent afterward"
            if verified
            else "target dismissal was not confirmed by before/after text evidence"
        ),
        "target_visible_before": was_visible,
        "target_visible_after": remains_visible,
    }


class VisualExecutionLoop:
    """Execute once, then retry observation—not potentially destructive input."""

    def __init__(
        self,
        *,
        capture: Callable[[Path], VisualSnapshot] = _capture_snapshot,
        wait: Callable[[float], None] = time.sleep,
        attempts: int = _VERIFY_ATTEMPTS,
        render_wait: float = _RENDER_WAIT_SECONDS,
        exclude_apps: list[str] | tuple[str, ...] | None = None,
        dry_run: bool = False,
        frame_diff_threshold: float = 0.015,
    ) -> None:
        self._capture = capture
        self._wait = wait
        self._attempts = max(1, min(int(attempts), _VERIFY_ATTEMPTS))
        self._render_wait = max(0.0, float(render_wait))
        env_dry_run = os.environ.get("JARVIS_DRY_RUN", "").strip().casefold() in {
            "1", "true", "yes", "on"
        }
        self.dry_run = bool(dry_run or env_dry_run)
        configured = tuple(
            str(term).strip().casefold()
            for term in (exclude_apps or ())
            if str(term).strip()
        )
        self.exclude_apps = tuple(dict.fromkeys((*configured, *_exclude_apps())))
        try:
            env_threshold = float(
                os.environ.get("JARVIS_FRAME_DIFF_THRESHOLD", frame_diff_threshold)
            )
        except (TypeError, ValueError):
            env_threshold = frame_diff_threshold
        self.frame_diff_threshold = max(
            0.0,
            min(env_threshold, 1.0),
        )
        self._last_sent_frame: bytes | None = None
        self._last_before_frame: bytes | None = None
        self._last_after_frame: bytes | None = None
        self._force_next_frame = True
        with _FRAME_BUFFER_LOCK:
            _VISUAL_LOOPS.add(self)

    def clear_frame_buffers(self) -> None:
        self._last_sent_frame = None
        self._last_before_frame = None
        self._last_after_frame = None
        self._force_next_frame = True

    def request_abort(self) -> bool:
        return request_abort()

    def request_pause(self) -> bool:
        return request_pause()

    def resume(self) -> bool:
        self._force_next_frame = True
        return resume()

    def record_escape_press(self, *, now: float | None = None) -> bool:
        return record_escape_press(now=now)

    def _wait_while_paused(self, event: threading.Event) -> bool:
        while paused_event.is_set() and not event.is_set():
            self._wait(0.05)
        return not event.is_set()

    def should_send_frame(self, image: Any, *, force_capture: bool = False) -> bool:
        """Return whether a vision/planner frame is materially different."""
        thumbnail = _frame_thumbnail(image)
        if not thumbnail:
            return True
        diff = _frame_diff(self._last_sent_frame, thumbnail)
        if force_capture or self._force_next_frame or self._last_sent_frame is None:
            self._last_sent_frame = thumbnail
            self._force_next_frame = False
            return True
        if diff < self.frame_diff_threshold:
            print(
                f"[Skydive][VISION] Unchanged frame skipped (diff={diff:.4f})"
            )
            return False
        self._last_sent_frame = thumbnail
        return True

    def _capture_memory_frame(self) -> bytes | None:
        exclusion_reason = foreground_window_exclusion_reason(self.exclude_apps)
        if exclusion_reason is not None:
            clear_privacy_buffers()
            print("[Skydive][PRIVACY] Excluded window skipped")
            return None
        image = _capture_image()
        try:
            return _frame_thumbnail(image)
        finally:
            try:
                image.close()
            except Exception:
                pass

    def _screen_verification_metadata(self) -> dict[str, Any]:
        delta = _frame_diff(self._last_before_frame, self._last_after_frame)
        if self._last_before_frame is None or self._last_after_frame is None:
            delta = 0.0
        return {
            "screen_changed": delta > self.frame_diff_threshold,
            "frame_delta": delta,
        }

    def execute(
        self,
        action: Callable[[], str],
        *,
        expected_outcome: str = "",
        retry_safe: bool = False,
        abort: threading.Event | None = None,
        on_status: Callable[[str], None] | None = None,
        step_name: str = "computer action",
        manage_abort: bool = True,
        allow_without_capture: bool = False,
        force_capture: bool = False,
        target_to_dismiss: str | None = None,
    ) -> VisualExecutionResult:
        """Capture before/after locally and verify up to three times.

        By default, input is never replayed: a click or keystroke may have
        succeeded even when its visual result is ambiguous. Callers may opt in
        only for an idempotent operation. Snapshots and expected text stay local.
        """
        event = abort or abort_event
        managed_event = begin_abortable_task() if manage_abort else event
        snapshots: list[VisualSnapshot] = []
        self._last_before_frame = None
        self._last_after_frame = None
        try:
            if managed_event.is_set():
                return VisualExecutionResult(
                    action_result="Action not executed; stop requested.",
                    verified=False,
                    attempts=0,
                    modal_detected=False,
                    reason="aborted before observation",
                    aborted=True,
                )
            if not self._wait_while_paused(managed_event):
                return _aborted_result(
                    "aborted while execution was paused",
                    action_result="Action not executed; stop requested.",
                )
            if _foreground_window_is_excluded(self.exclude_apps):
                print("[Skydive][PRIVACY] Excluded window skipped")
                return VisualExecutionResult(
                    action_result="Action not executed: excluded window.",
                    verified=False,
                    attempts=0,
                    modal_detected=False,
                    reason="excluded foreground window",
                    aborted=False,
                )
            _notify(on_status, f"Observing screen before {step_name}.")
            with tempfile.TemporaryDirectory(prefix="jarvis-visual-") as raw_dir:
                temp_dir = Path(raw_dir)
                before_path = temp_dir / "before.jpg"
                after_path = temp_dir / "after.jpg"
                try:
                    before = self._capture(before_path)
                    snapshots.append(before)
                except Exception as exc:
                    capture_reason = (
                        f"pre-action screenshot unavailable ({type(exc).__name__})"
                    )
                    if managed_event.is_set():
                        return _aborted_result(
                            "aborted after observation",
                            action_result="Action not executed; stop requested.",
                        )
                    if allow_without_capture:
                        _notify(
                            on_status,
                            f"Acting with structural evidence: {step_name}.",
                        )
                        self._last_before_frame = self._capture_memory_frame()
                        try:
                            action_result = action()
                        except VisualActionAborted:
                            return _aborted_result("aborted before input delivery")
                        if not self.dry_run:
                            self._wait(0.15)
                        self._last_after_frame = self._capture_memory_frame()
                        if managed_event.is_set():
                            return _aborted_result(
                                "stop requested after structurally grounded action",
                                action_result=action_result,
                                attempts=0,
                            )
                        return VisualExecutionResult(
                            action_result=action_result,
                            verified=False,
                            attempts=0,
                            modal_detected=False,
                            reason=(
                                f"{capture_reason}; action used its explicit "
                                "structural/oracle evidence"
                            ),
                            metadata=self._screen_verification_metadata(),
                        )
                    return VisualExecutionResult(
                        action_result="Not executed: screenshot verification is unavailable.",
                        verified=False,
                        attempts=0,
                        modal_detected=False,
                        reason=capture_reason,
                    )

                if managed_event.is_set():
                    return _aborted_result("aborted after observation")
                if not self._wait_while_paused(managed_event):
                    return _aborted_result(
                        "aborted while execution was paused",
                        action_result="Action not executed; stop requested.",
                    )
                _notify(on_status, f"Acting: {step_name}.")
                self._last_before_frame = self._capture_memory_frame()
                try:
                    action_result = action()
                except VisualActionAborted:
                    return _aborted_result("aborted before input delivery")
                if not self.dry_run:
                    self._wait(0.15)
                self._last_after_frame = self._capture_memory_frame()
                last_after: VisualSnapshot | None = None
                assertion: dict[str, Any] = {"reason": "no post-action snapshot was available"}
                for attempt in range(1, self._attempts + 1):
                    if attempt == 1 and self._render_wait:
                        if not _abortable_wait(
                            self._render_wait,
                            event=managed_event,
                            wait=self._wait,
                        ):
                            return _aborted_result(
                                "aborted during post-action render wait",
                                action_result=action_result,
                                attempts=attempt - 1,
                            )
                    try:
                        last_after = self._capture(after_path)
                        snapshots.append(last_after)
                    except Exception as exc:
                        return VisualExecutionResult(
                            action_result=action_result,
                            verified=False,
                            attempts=attempt,
                            modal_detected=False,
                            reason=f"post-action screenshot unavailable ({type(exc).__name__})",
                            aborted=managed_event.is_set(),
                            metadata=self._screen_verification_metadata(),
                        )

                    if _has_modal(last_after):
                        _notify(on_status, f"Verification stopped: error dialog after {step_name}.")
                        return VisualExecutionResult(
                            action_result=action_result,
                            verified=False,
                            attempts=attempt,
                            modal_detected=True,
                            reason="unexpected error or warning dialog detected; stopped safely",
                            aborted=managed_event.is_set(),
                            metadata=self._screen_verification_metadata(),
                        )
                    if target_to_dismiss:
                        assertion = _target_dismissal_evidence(
                            before,
                            last_after,
                            target_to_dismiss,
                        )
                    else:
                        assertion = _assert_transition(
                            before,
                            last_after,
                            expected_outcome,
                        )
                    if assertion.get("verified") is True:
                        _notify(on_status, f"Verified: {step_name}.")
                        return VisualExecutionResult(
                            action_result=action_result,
                            verified=not managed_event.is_set(),
                            attempts=attempt,
                            modal_detected=False,
                            reason=(
                                "stop requested after the action; state observed"
                                if managed_event.is_set()
                                else str(assertion.get("reason") or "state verified")
                            ),
                            aborted=managed_event.is_set(),
                            metadata=self._screen_verification_metadata(),
                        )
                    if managed_event.is_set():
                        return _aborted_result(
                            "aborted during post-action verification",
                            action_result=action_result,
                            attempts=attempt,
                        )
                    if attempt < self._attempts:
                        if not _abortable_wait(
                            self._render_wait or 0.1,
                            event=managed_event,
                            wait=self._wait,
                        ):
                            return _aborted_result(
                                "aborted while waiting to verify action",
                                action_result=action_result,
                                attempts=attempt,
                            )
                        if retry_safe:
                            if managed_event.is_set():
                                return _aborted_result(
                                    "aborted before repeat-safe action retry",
                                    action_result=action_result,
                                    attempts=attempt,
                                )
                            action_result = action()

                _notify(on_status, f"Unverified: {step_name}.")
                return VisualExecutionResult(
                    action_result=action_result,
                    verified=False,
                    attempts=self._attempts,
                    modal_detected=False,
                    reason=(
                        str(assertion.get("reason"))
                        if last_after is not None
                        else "no post-action snapshot was available"
                    ) + (
                        "; repeat-safe action was retried"
                        if retry_safe and self._attempts > 1
                        else "; input was not replayed"
                    ),
                    aborted=managed_event.is_set(),
                    metadata=self._screen_verification_metadata(),
                )
        finally:
            self._last_before_frame = None
            self._last_after_frame = None
            for snapshot in snapshots:
                close = getattr(snapshot.image, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
            if manage_abort:
                end_abortable_task()


    def execute_steps(
        self,
        steps: list[VisualStep] | tuple[VisualStep, ...],
        *,
        on_status: Callable[[str], None] | None = None,
        abort: threading.Event | None = None,
    ) -> VisualSequenceResult:
        """Run observe/narrate/act/verify serially; stop before the next step on uncertainty."""
        event = begin_abortable_task() if abort is None else abort
        managed = abort is None
        results: list[VisualExecutionResult] = []
        try:
            for index, step in enumerate(steps, start=1):
                if event.is_set():
                    return VisualSequenceResult(
                        tuple(results), len(results), False, True,
                        f"aborted before step {index}",
                    )
                while paused_event.is_set() and not event.is_set():
                    self._wait(0.05)
                if event.is_set():
                    return VisualSequenceResult(
                        tuple(results), len(results), False, True,
                        f"aborted while paused before step {index}",
                    )
                _notify(on_status, f"Step {index}/{len(steps)}: {step.name}.")
                result = self.execute(
                    step.action,
                    expected_outcome=step.expected_outcome,
                    abort=event,
                    on_status=lambda text, i=index, n=None: _notify(
                        on_status,
                        f"Step {i}/{len(steps) if n is None else n}: {text}",
                    ),
                    step_name=step.name,
                    manage_abort=False,
                )
                results.append(result)
                if result.aborted:
                    return VisualSequenceResult(
                        tuple(results), len(results), False, True, result.reason,
                    )
                if not result.verified:
                    return VisualSequenceResult(
                        tuple(results), len(results), False, False, result.reason,
                    )
            return VisualSequenceResult(
                tuple(results), len(results), True, False, "all steps verified",
            )
        finally:
            if managed:
                end_abortable_task()


def _notify(callback: Callable[[str], None] | None, message: str) -> None:
    if callback is not None:
        try:
            callback(message)
        except Exception:
            pass


_LIVE_FRAME_GATE: VisualExecutionLoop | None = None


def should_send_live_frame(image: Any, *, force_capture: bool = False) -> bool:
    """Apply perceptual frame-diff gating to the Live screen dispatch path."""
    global _LIVE_FRAME_GATE
    exclusion_reason = foreground_window_exclusion_reason()
    if exclusion_reason is not None:
        clear_privacy_buffers()
        print(
            "[Skydive][PRIVACY] Excluded window skipped "
            f"({scrub_sensitive_text(exclusion_reason)})"
        )
        return False
    if _LIVE_FRAME_GATE is None:
        _LIVE_FRAME_GATE = VisualExecutionLoop()
    return _LIVE_FRAME_GATE.should_send_frame(
        image,
        force_capture=force_capture,
    )


def _aborted_result(
    reason: str,
    *,
    action_result: str = "Action stopped by user.",
    attempts: int = 0,
) -> VisualExecutionResult:
    return VisualExecutionResult(
        action_result=action_result,
        verified=False,
        attempts=attempts,
        modal_detected=False,
        reason=reason,
        aborted=True,
    )
