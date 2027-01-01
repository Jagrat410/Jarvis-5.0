"""Deterministic Win32 window-state snapshots and launch/focus verification."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any

DWMWA_CLOAKED = 14


@dataclass(frozen=True)
class WindowRecord:
    hwnd: int
    title: str
    class_name: str
    process_id: int
    process_name: str
    rect: tuple[int, int, int, int]


@dataclass(frozen=True)
class WindowSnapshot:
    foreground_hwnd: int | None
    foreground_title: str
    windows: dict[int, WindowRecord]


@dataclass(frozen=True)
class WindowVerificationResult:
    verified: bool
    method: str
    matched_hwnd: int | None
    matched_title: str | None
    matched_process: str | None
    new_hwnds: tuple[int, ...]
    elapsed_ms: int
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "method": self.method,
            "matched_hwnd": self.matched_hwnd,
            "matched_title": self.matched_title,
            "matched_process": self.matched_process,
            "new_hwnds": list(self.new_hwnds),
            "elapsed_ms": self.elapsed_ms,
            "reason": self.reason,
        }


_ALIASES = {
    "google chrome": ("chrome", "google chrome"),
    "chrome": ("chrome", "google chrome"),
    "microsoft edge": ("msedge", "edge", "microsoft edge"),
    "edge": ("msedge", "edge", "microsoft edge"),
    "visual studio code": ("code", "visual studio code"),
    "vs code": ("code", "visual studio code"),
    "notepad": ("notepad", "windowsnotepad"),
    "file explorer": ("explorer", "file explorer"),
    "explorer": ("explorer", "file explorer"),
}


def _target_terms(target_name: str) -> tuple[str, ...]:
    target = " ".join(str(target_name or "").casefold().split())
    return tuple(dict.fromkeys((target, *_ALIASES.get(target, ())))) if target else ()


def _matches(record: WindowRecord, target_name: str) -> bool:
    return matches_target_identity(
        record.title,
        record.process_name,
        target_name,
    )


def matches_target_identity(
    title: str | None,
    process_name: str | None,
    target_name: str,
) -> bool:
    terms = _target_terms(target_name)
    if not terms:
        return False
    title = str(title or "").casefold()
    process = str(process_name or "").casefold()
    return any(term in title or term in process for term in terms)


def _read_process_name(kernel32, process_id: int) -> str:
    if process_id <= 0:
        return ""
    handle = None
    try:
        handle = kernel32.OpenProcess(0x1000, False, process_id)
        if not handle:
            return ""
        length = 32768
        buffer = __import__("ctypes").create_unicode_buffer(length)
        size = __import__("ctypes").c_ulong(length)
        if not kernel32.QueryFullProcessImageNameW(
            handle, 0, buffer, __import__("ctypes").byref(size),
        ):
            return ""
        return buffer.value.rsplit("\\", 1)[-1]
    except Exception:
        return ""
    finally:
        if handle:
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass


def _is_cloaked(dwmapi, hwnd: int) -> bool:
    if dwmapi is None:
        return False
    try:
        import ctypes

        cloaked = ctypes.c_int()
        result = dwmapi.DwmGetWindowAttribute(
            hwnd,
            DWMWA_CLOAKED,
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        if result == 0:
            return cloaked.value != 0
        return False
    except Exception:
        return False


def _capture_with_apis(user32, dwmapi=None, kernel32=None) -> WindowSnapshot:
    import ctypes
    from ctypes import wintypes

    windows: dict[int, WindowRecord] = {}
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    if dwmapi is not None:
        dwmapi.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
        ]
        dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
    if kernel32 is not None:
        kernel32.OpenProcess.argtypes = [
            wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
        ]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

    @callback_type
    def collect(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd) or _is_cloaked(dwmapi, int(hwnd)):
            return True

        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        left, top, right, bottom = (
            int(rect.left), int(rect.top), int(rect.right), int(rect.bottom),
        )
        if right <= left or bottom <= top:
            return True

        title_length = max(0, user32.GetWindowTextLengthW(hwnd))
        title_buffer = ctypes.create_unicode_buffer(min(title_length + 1, 2048))
        user32.GetWindowTextW(hwnd, title_buffer, len(title_buffer))
        class_buffer = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, class_buffer, len(class_buffer))
        process_id = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
        pid = int(process_id.value)
        process_name = _read_process_name(kernel32, pid) if kernel32 else ""
        handle = int(hwnd)
        windows[handle] = WindowRecord(
            hwnd=handle,
            title=title_buffer.value,
            class_name=class_buffer.value,
            process_id=pid,
            process_name=process_name,
            rect=(left, top, right, bottom),
        )
        return True

    user32.EnumWindows(callback_type(collect), 0)
    foreground = int(user32.GetForegroundWindow() or 0) or None
    foreground_title = windows[foreground].title if foreground in windows else ""
    if foreground and not foreground_title:
        length = max(0, user32.GetWindowTextLengthW(foreground))
        buffer = ctypes.create_unicode_buffer(min(length + 1, 2048))
        user32.GetWindowTextW(foreground, buffer, len(buffer))
        foreground_title = buffer.value
    return WindowSnapshot(foreground, foreground_title, windows)


def capture_window_snapshot() -> WindowSnapshot:
    """Capture visible, uncloaked, non-zero-size top-level windows on Windows."""
    if os.name != "nt":
        return WindowSnapshot(None, "", {})
    import ctypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    except OSError:
        dwmapi = None
    return _capture_with_apis(user32, dwmapi, kernel32)


def verify_launch_or_focus(
    before_snapshot: WindowSnapshot,
    target_name: str,
    timeout: float = 4.0,
    poll_interval: float = 0.15,
    *,
    action: str = "open_application",
) -> WindowVerificationResult:
    """Verify a launch/focus by comparing bounded Win32 window snapshots."""
    started = time.monotonic()
    deadline = started + max(0.0, float(timeout))
    before_hwnds = set(before_snapshot.windows)
    before_foreground = before_snapshot.foreground_hwnd
    last_snapshot = before_snapshot
    last_new: tuple[int, ...] = ()

    while True:
        after = capture_window_snapshot()
        last_snapshot = after
        last_new = tuple(sorted(set(after.windows) - before_hwnds))
        elapsed = int((time.monotonic() - started) * 1000)

        if action in {"open_application", "launch", "open"} and last_new:
            record = after.windows[last_new[-1]]
            return WindowVerificationResult(
                True,
                "new_window",
                record.hwnd,
                record.title or None,
                record.process_name or None,
                last_new,
                elapsed,
                "a new visible, uncloaked top-level window appeared",
            )

        foreground = after.windows.get(after.foreground_hwnd)
        if (
            action in {"focus_application", "focus", "focus_window"}
            and after.foreground_hwnd
            and after.foreground_hwnd != before_foreground
            and foreground is not None
            and _matches(foreground, target_name)
        ):
            return WindowVerificationResult(
                True,
                "foreground_transition",
                foreground.hwnd,
                foreground.title or None,
                foreground.process_name or None,
                last_new,
                elapsed,
                "the foreground HWND changed to a visible window",
            )

        matched = None
        if action not in {"focus_application", "focus", "focus_window"}:
            matched = next(
                (
                    record for record in after.windows.values()
                    if _matches(record, target_name)
                ),
                None,
            )
        if matched is not None:
            return WindowVerificationResult(
                True,
                "title_or_process_match",
                matched.hwnd,
                matched.title or None,
                matched.process_name or None,
                last_new,
                elapsed,
                "a visible window title or process name matched the target",
            )

        if time.monotonic() >= deadline:
            break
        time.sleep(min(max(0.01, poll_interval), max(0.0, deadline - time.monotonic())))

    elapsed = int((time.monotonic() - started) * 1000)
    matched = last_snapshot.windows.get(last_snapshot.foreground_hwnd)
    reason = (
        "the foreground HWND did not change to a matching visible window"
        if action in {"focus_application", "focus", "focus_window"}
        else "no new window or matching title/process appeared"
    )
    return WindowVerificationResult(
        False,
        "none",
        matched.hwnd if matched else None,
        matched.title or None if matched else None,
        matched.process_name or None if matched else None,
        last_new,
        elapsed,
        reason,
    )


class WindowOracle:
    """Object facade for gateway injection and direct launch/focus callers."""

    @property
    def available(self) -> bool:
        return os.name == "nt"

    def capture_window_snapshot(self) -> WindowSnapshot:
        return capture_window_snapshot()

    def foreground_window(self, snapshot: WindowSnapshot | None = None) -> WindowRecord | None:
        """Return the visible foreground window record, if available."""
        current = snapshot or capture_window_snapshot()
        if current.foreground_hwnd is None:
            return None
        return current.windows.get(current.foreground_hwnd)

    def verify_launch_or_focus(self, *args, **kwargs) -> WindowVerificationResult:
        return verify_launch_or_focus(*args, **kwargs)

    @staticmethod
    def matches_target_identity(
        title: str | None,
        process_name: str | None,
        target_name: str,
    ) -> bool:
        return matches_target_identity(title, process_name, target_name)
