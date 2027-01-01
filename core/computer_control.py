"""Explicit, allowlisted desktop controls for JARVIS."""

from datetime import datetime
from pathlib import Path
import shutil
import subprocess
import ctypes
from ctypes import wintypes
import os
import re
import sys
import time
import uuid
from typing import Any, Callable

from core.privacy import scrub_sensitive_text, scrub_window_title
from core.visual_loop import VisualActionAborted


def _check_action_abort() -> None:
    from core.visual_loop import raise_if_aborted

    raise_if_aborted()


def _wait_action_abortable(seconds: float) -> None:
    from core.visual_loop import abort_event, raise_if_aborted

    if abort_event.wait(max(0.0, seconds)):
        raise_if_aborted()


if os.name == "nt":
    from pywinauto.application import Application
else:
    Application = None


class ComputerController:
    """Perform explicit user-visible computer actions through an allowlist."""

    _FOREGROUND_ACTIVATION_TIMEOUT_SECONDS = 0.5
    _UIA_CONNECT_TIMEOUT_SECONDS = 2.0
    _UIA_ELEMENT_TIMEOUT_SECONDS = 0.5
    _UIA_RETRY_BACKOFF_SECONDS = (0.05, 0.1, 0.2)

    _WINDOWS_APPS = {
        "notepad": "notepad.exe",
        "wordpad": "wordpad.exe",
        "dummy": "dummy_target.py",
        "test target": "dummy_target.py",
        "charmap": "charmap.exe",
        "character map": "charmap.exe",
        "calculator": "calc.exe",
        "calc": "calc.exe",
        "vscode": "code.exe",
        "vs code": "code.exe",
        "visual studio code": "code.exe",
        "code": "code.exe",
        "chrome": "chrome.exe",
        "google chrome": "chrome.exe",
        "edge": "msedge.exe",
        "firefox": "firefox.exe",
    }

    _KEY_ALIASES = {
        "CTRL": "ctrl", "CONTROL": "ctrl", "ESC": "esc", "ESCAPE": "esc",
        "ENTER": "enter", "RETURN": "enter", "TAB": "tab", "SHIFT": "shift",
        "ALT": "alt", "BACKSPACE": "backspace", "SPACE": "space", "UP": "up",
        "DOWN": "down", "LEFT": "left", "RIGHT": "right", "HOME": "home",
        "END": "end", "DELETE": "delete",
    }

    def __init__(
        self,
        screenshot_dir: str | Path | None = None,
        pointer_callback: Callable[[int, int, str, int, str], bool] | None = None,
    ):
        self.screenshot_dir = Path(screenshot_dir or Path(__file__).parent / "workspace" / "screenshots")
        self._pointer_callback = pointer_callback
        self.last_focus_failure: str | None = None
        self.last_focus_diagnostics: dict[str, object] = {}
        self.last_launched_process_id: int | None = None
        self.last_launched_application: str | None = None
        self.last_launched_at: float | None = None
        self.last_launched_window_handle: int | None = None
        self.last_launched_process_created_at: float | None = None
        self._last_focused_window_handle: int | None = None
        self._last_focused_process_id: int | None = None
        self._last_focused_process_created_at: float | None = None
        self._last_focused_application: str | None = None

    @staticmethod
    def _enumerate_packaged_windows(app_user_model_id: str) -> dict[int, int]:
        """Map visible top-level windows with this package identity to their PIDs."""
        if os.name != "nt":
            raise OSError("Packaged application window discovery requires Windows.")

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        hwnd_type = wintypes.HWND
        user32.EnumWindows.argtypes = [
            ctypes.WINFUNCTYPE(wintypes.BOOL, hwnd_type, wintypes.LPARAM),
            wintypes.LPARAM,
        ]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [hwnd_type]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowThreadProcessId.argtypes = [
            hwnd_type, ctypes.POINTER(wintypes.DWORD),
        ]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        get_app_id = kernel32.GetApplicationUserModelId
        get_app_id.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(ctypes.c_uint32),
            wintypes.LPWSTR,
        ]
        get_app_id.restype = ctypes.c_long

        windows: dict[int, int] = {}
        app_ids_by_pid: dict[int, str | None] = {}
        insufficient_buffer = 122
        query_limited_information = 0x1000

        @ctypes.WINFUNCTYPE(wintypes.BOOL, hwnd_type, wintypes.LPARAM)
        def callback(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            process_id = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
            pid = int(process_id.value)
            if pid <= 0:
                return True
            if pid not in app_ids_by_pid:
                process = kernel32.OpenProcess(
                    query_limited_information, False, pid,
                )
                if not process:
                    app_ids_by_pid[pid] = None
                    return True
                try:
                    length = ctypes.c_uint32()
                    status = get_app_id(process, ctypes.byref(length), None)
                    if status != insufficient_buffer or length.value <= 0:
                        app_ids_by_pid[pid] = None
                    else:
                        value = ctypes.create_unicode_buffer(length.value)
                        status = get_app_id(
                            process, ctypes.byref(length), value,
                        )
                        app_ids_by_pid[pid] = value.value if status == 0 else None
                finally:
                    kernel32.CloseHandle(process)
            if app_ids_by_pid[pid] == app_user_model_id:
                windows[int(hwnd)] = pid
            return True

        if not user32.EnumWindows(callback, 0):
            raise OSError("Windows application-window enumeration failed.")
        return windows

    @staticmethod
    def _process_created_at(pid: int) -> float | None:
        try:
            import psutil
        except ImportError:
            return None
        try:
            return float(psutil.Process(pid).create_time())
        except (OSError, psutil.Error):
            return None

    @classmethod
    def _find_new_packaged_window(
        cls,
        app_user_model_id: str,
        previous_windows: dict[int, int],
        launched_after: float,
        *,
        timeout_seconds: float = 5.0,
    ) -> tuple[int, int] | None:
        deadline = time.monotonic() + timeout_seconds
        while True:
            _check_action_abort()
            current_windows = cls._enumerate_packaged_windows(app_user_model_id)
            candidates = []
            for handle, pid in current_windows.items():
                if handle in previous_windows:
                    continue
                created_at = cls._process_created_at(pid)
                if created_at is not None and created_at >= launched_after:
                    candidates.append((handle, pid))
            if len(candidates) == 1:
                return candidates[0]
            if len(candidates) > 1 or time.monotonic() >= deadline:
                return None
            _wait_action_abortable(0.05)

    @staticmethod
    def _activate_packaged_notepad() -> tuple[int, float]:
        if os.name != "nt":
            raise OSError("Packaged Notepad activation requires Windows.")

        app_id = "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"
        clsid = uuid.UUID("45BA127D-10A8-46EA-8AB7-56EA9078943C")
        iid = uuid.UUID("2E941141-7F97-4756-BA1D-9DECDE894A3D")
        clsid_guid = (ctypes.c_ubyte * 16).from_buffer_copy(clsid.bytes_le)
        iid_guid = (ctypes.c_ubyte * 16).from_buffer_copy(iid.bytes_le)
        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoCreateInstance.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint,
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        ]
        ole32.CoCreateInstance.restype = ctypes.c_long
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None
        start_time = time.time()
        initialized = ole32.CoInitializeEx(None, 0x2)
        if initialized < 0 and initialized != -2147417850:
            raise OSError("Notepad activation initialization failed.")
        should_uninitialize = initialized in {0, 1}
        manager = ctypes.c_void_p()
        try:
            hr = ole32.CoCreateInstance(
                ctypes.byref(clsid_guid),
                None,
                0x4,
                ctypes.byref(iid_guid),
                ctypes.byref(manager),
            )
            if hr < 0 or not manager.value:
                raise OSError("Notepad activation manager is unavailable.")
            vtable = ctypes.cast(
                manager, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)),
            ).contents
            activate_type = ctypes.WINFUNCTYPE(
                ctypes.c_long,
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_uint,
                ctypes.POINTER(ctypes.c_uint),
            )
            activate = activate_type(vtable[3])
            pid = ctypes.c_uint()
            hr = activate(manager, app_id, None, 0, ctypes.byref(pid))
            if hr < 0 or pid.value == 0:
                raise OSError("Packaged Notepad activation failed.")
            return int(pid.value), start_time
        finally:
            if manager.value:
                vtable = ctypes.cast(
                    manager, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)),
                ).contents
                release_type = ctypes.WINFUNCTYPE(
                    ctypes.c_ulong, ctypes.c_void_p,
                )
                release_type(vtable[2])(manager)
            if should_uninitialize:
                ole32.CoUninitialize()

    @staticmethod
    def _minimize_console_window() -> None:
        if os.name != "nt":
            return
        _check_action_abort()
        ctypes.windll.user32.ShowWindow(ctypes.windll.kernel32.GetConsoleWindow(), 6)
        _wait_action_abortable(1.5)

    def open_application(self, name: str) -> str:
        _check_action_abort()
        if not isinstance(name, str):
            return "Application name must be text."
        self.last_launched_process_id = None
        self.last_launched_application = None
        self.last_launched_at = None
        self.last_launched_window_handle = None
        self.last_launched_process_created_at = None
        self._last_focused_window_handle = None
        self._last_focused_process_id = None
        self._last_focused_process_created_at = None
        self._last_focused_application = None
        target = self._WINDOWS_APPS.get(name.strip().lower())
        if target is None:
            return f"Application '{name}' is not in the safe allowlist."
        dummy_script = Path(__file__).with_name("dummy_target.py")
        if target == "dummy_target.py":
            if not dummy_script.is_file():
                return "Could not find the JARVIS dummy target script."
            executable = sys.executable
        else:
            executable = shutil.which(target)
        if executable is None and target == "wordpad.exe":
            install_roots = dict.fromkeys(filter(None, (
                os.environ.get("ProgramFiles"),
                os.environ.get("ProgramFiles(x86)"),
            )))
            for root in install_roots:
                candidate = Path(root) / "Windows NT" / "Accessories" / target
                if candidate.is_file():
                    executable = str(candidate)
                    break
        if executable is None and target in {
            "notepad.exe", "wordpad.exe", "calc.exe", "charmap.exe",
        }:
            executable = target
        if executable is None:
            return f"Could not find {name} on this computer."
        try:
            self._minimize_console_window()
            if os.name == "nt" and name.strip().casefold() == "notepad":
                app_user_model_id = "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App"
                existing_windows = self._enumerate_packaged_windows(app_user_model_id)
                pid, started_at = self._activate_packaged_notepad()
                self.last_launched_process_id = pid
                self.last_launched_application = name.strip().lower()
                self.last_launched_at = started_at
                window = self._find_new_packaged_window(
                    app_user_model_id, existing_windows, started_at,
                )
                if window is None:
                    current_windows = self._enumerate_packaged_windows(
                        app_user_model_id,
                    )
                    activated_windows = [
                        (handle, window_pid)
                        for handle, window_pid in current_windows.items()
                        if window_pid == pid
                    ]
                    if len(activated_windows) == 1:
                        window = activated_windows[0]
                    else:
                        from pywinauto.findwindows import ElementNotFoundError

                        try:
                            uia_app = Application(backend="uia").connect(
                                title_re=r".*Notepad",
                                timeout=5,
                            )
                            main_win = uia_app.top_window()
                            title = main_win.window_text()
                            window_handle = main_win.handle
                            window_pid = main_win.process_id()
                        except (
                            ElementNotFoundError,
                            OSError,
                            RuntimeError,
                            TimeoutError,
                            TypeError,
                            ValueError,
                        ) as exc:
                            self.last_launched_process_id = None
                            self.last_launched_window_handle = None
                            return (
                                "Unable to resolve the activated Notepad UIA "
                                f"window: {exc}"
                            )
                        if (
                            re.fullmatch(
                                r".*Notepad", title, flags=re.IGNORECASE,
                            ) is None
                            or isinstance(window_handle, bool)
                            or not isinstance(window_handle, int)
                            or window_handle <= 0
                            or isinstance(window_pid, bool)
                            or not isinstance(window_pid, int)
                            or window_pid <= 0
                        ):
                            self.last_launched_process_id = None
                            self.last_launched_window_handle = None
                            return (
                                "Unable to validate the activated Notepad UIA "
                                "window identity."
                            )
                        window = (window_handle, window_pid)
                window_handle, window_pid = window
                self.last_launched_process_id = window_pid
                self.last_launched_window_handle = window_handle
                self.last_launched_process_created_at = self._process_created_at(
                    window_pid,
                )
                _wait_action_abortable(0.5)
                return f"Successfully launched {name}."
            launched_at = time.time()
            command = (
                [sys.executable, str(dummy_script)]
                if target == "dummy_target.py" else [executable]
            )
            process = subprocess.Popen(command, shell=False)
            self.last_launched_process_id = int(process.pid)
            self.last_launched_application = name.strip().lower()
            self.last_launched_at = launched_at
            self.last_launched_process_created_at = self._process_created_at(
                self.last_launched_process_id,
            )
        except OSError as exc:
            return f"Unable to launch {name}: {exc}"
        return f"Successfully launched {name}."

    @staticmethod
    def _application_title_pattern(name: str) -> str:
        patterns = {
            "notepad": r".*Notepad.*",
            "wordpad": r".*WordPad.*",
            "dummy": r"^JARVIS Target Window$",
            "test target": r"^JARVIS Target Window$",
            "charmap": r".*Character Map.*",
            "character map": r".*Character Map.*",
            "calculator": r".*Calculator.*",
            "calc": r".*Calculator.*",
            "vscode": r".*Visual Studio Code.*",
            "vs code": r".*Visual Studio Code.*",
            "visual studio code": r".*Visual Studio Code.*",
            "code": r".*Visual Studio Code.*",
            "chrome": r".*Google Chrome.*",
            "google chrome": r".*Google Chrome.*",
            "edge": r".*Microsoft Edge.*",
            "firefox": r".*Mozilla Firefox.*",
        }
        try:
            return patterns[name.strip().casefold()]
        except (KeyError, AttributeError) as exc:
            raise ValueError("Application is not in the window-title allowlist.") from exc

    def _connect_uia_window(
        self,
        name: str,
        *,
        window_handle: int | None = None,
        process_id: int | None = None,
        process_created_at: float | None = None,
    ) -> Any:
        title_pattern = self._application_title_pattern(name)
        exact_target = any(
            value is not None
            for value in (window_handle, process_id, process_created_at)
        )
        if exact_target and (
            isinstance(window_handle, bool)
            or not isinstance(window_handle, int)
            or window_handle <= 0
            or isinstance(process_id, bool)
            or not isinstance(process_id, int)
            or process_id <= 0
            or isinstance(process_created_at, bool)
            or not isinstance(process_created_at, (int, float))
        ):
            raise ValueError("Owned application window identity is invalid.")
        if exact_target:
            current_created_at = self._process_created_at(process_id)
            if (
                current_created_at is None
                or abs(current_created_at - process_created_at) >= 0.01
            ):
                raise RuntimeError("PROCESS_IDENTITY_MISMATCH")
        last_error: Exception | None = None
        for attempt in range(len(self._UIA_RETRY_BACKOFF_SECONDS) + 1):
            _check_action_abort()
            try:
                app = Application(backend="uia").connect(
                    title_re=title_pattern,
                    timeout=self._UIA_CONNECT_TIMEOUT_SECONDS,
                )
                window = app.top_window()
                title = window.window_text()
                if re.fullmatch(title_pattern, title, flags=re.IGNORECASE) is None:
                    raise RuntimeError(
                        "The connected UIA window title did not match the target."
                    )
                handle = int(window.handle)
                actual_process_id = int(window.process_id())
                if exact_target:
                    actual_created_at = self._process_created_at(actual_process_id)
                    if (
                        handle != window_handle
                        or actual_process_id != process_id
                        or actual_created_at is None
                        or abs(actual_created_at - process_created_at) >= 0.01
                    ):
                        raise RuntimeError(
                            "The UIA window does not match the owned process identity."
                        )
                if not self._wait_for_uia_element(
                    window, self._UIA_ELEMENT_TIMEOUT_SECONDS,
                ):
                    raise RuntimeError("The target UIA window is not ready.")
                break
            except RuntimeError as exc:
                if "PROCESS_IDENTITY_MISMATCH" in str(exc):
                    raise
                last_error = exc
            except Exception as exc:
                last_error = exc
            if attempt >= len(self._UIA_RETRY_BACKOFF_SECONDS):
                raise RuntimeError(
                    "The target UIA window could not be connected or made ready."
                ) from last_error
            _wait_action_abortable(self._UIA_RETRY_BACKOFF_SECONDS[attempt])
        self.last_focus_diagnostics.update({
            "target_found": True,
            "target_title": scrub_window_title(title, 120),
            "target_class": str(window.class_name())[:120],
            "target_hwnd": handle,
            "target_process_id": actual_process_id,
        })
        return window

    @classmethod
    def _wait_for_uia_element(cls, element: Any, timeout_seconds: float) -> bool:
        """Wait briefly for a UIA wrapper to become visible and enabled."""
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        wait = getattr(element, "wait", None)
        if callable(wait):
            attempt = 0
            while True:
                _check_action_abort()
                remaining = deadline - time.monotonic()
                delay = cls._UIA_RETRY_BACKOFF_SECONDS[
                    min(attempt, len(cls._UIA_RETRY_BACKOFF_SECONDS) - 1)
                ]
                try:
                    wait("visible enabled", timeout=max(0.05, min(delay, remaining)))
                    return True
                except Exception as exc:
                    from pywinauto.findwindows import ElementNotFoundError

                    if isinstance(exc, ElementNotFoundError):
                        raise
                    if remaining <= 0:
                        return False
                    attempt += 1

        is_visible = getattr(element, "is_visible", None)
        is_enabled = getattr(element, "is_enabled", None)
        if not callable(is_visible) and not callable(is_enabled):
            return True
        attempt = 0
        while True:
            _check_action_abort()
            try:
                if (
                    (not callable(is_visible) or is_visible())
                    and (not callable(is_enabled) or is_enabled())
                ):
                    return True
            except Exception:
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            delay = cls._UIA_RETRY_BACKOFF_SECONDS[
                min(attempt, len(cls._UIA_RETRY_BACKOFF_SECONDS) - 1)
            ]
            _wait_action_abortable(min(delay, remaining))
            attempt += 1

    @staticmethod
    def _window_is_foreground(window: Any) -> bool:
        try:
            hwnd = int(window.handle)
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetForegroundWindow.restype = wintypes.HWND
            foreground = user32.GetForegroundWindow()
            if not foreground:
                return False
            if int(foreground) == hwnd:
                return True
            user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            user32.GetAncestor.restype = wintypes.HWND
            root_owner = 3
            foreground_root = user32.GetAncestor(foreground, root_owner)
            target_root = user32.GetAncestor(wintypes.HWND(hwnd), root_owner)
            return bool(foreground_root and target_root and foreground_root == target_root)
        except Exception:
            return False

    @classmethod
    def _force_win32_foreground(cls, window: Any) -> bool:
        """Retry foreground activation while temporarily sharing input queues."""
        attached_threads: list[tuple[int, int]] = []
        foreground_verified = False
        detach_succeeded = True
        try:
            hwnd = int(window.handle)
            if hwnd <= 0:
                return False
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.GetWindowThreadProcessId.argtypes = [
                wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
            ]
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            user32.IsWindow.argtypes = [wintypes.HWND]
            user32.IsWindow.restype = wintypes.BOOL
            user32.IsIconic.argtypes = [wintypes.HWND]
            user32.IsIconic.restype = wintypes.BOOL
            user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.ShowWindow.restype = wintypes.BOOL
            user32.BringWindowToTop.argtypes = [wintypes.HWND]
            user32.BringWindowToTop.restype = wintypes.BOOL
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            user32.SetForegroundWindow.restype = wintypes.BOOL
            user32.AttachThreadInput.argtypes = [
                wintypes.DWORD, wintypes.DWORD, wintypes.BOOL,
            ]
            user32.AttachThreadInput.restype = wintypes.BOOL
            kernel32.GetCurrentThreadId.restype = wintypes.DWORD
            target_hwnd = wintypes.HWND(hwnd)
            if not user32.IsWindow(target_hwnd):
                return False
            target_thread = int(
                user32.GetWindowThreadProcessId(target_hwnd, None)
            )
            if target_thread <= 0:
                return False
            foreground = user32.GetForegroundWindow()
            foreground_thread = (
                int(user32.GetWindowThreadProcessId(foreground, None))
                if foreground else 0
            )
            current_thread = int(kernel32.GetCurrentThreadId())
            for source_thread in dict.fromkeys(
                (foreground_thread, current_thread),
            ):
                if source_thread and source_thread != target_thread:
                    if user32.AttachThreadInput(
                        source_thread, target_thread, True,
                    ):
                        attached_threads.append((source_thread, target_thread))
            if user32.IsIconic(target_hwnd):
                user32.ShowWindow(target_hwnd, 9)
            user32.BringWindowToTop(target_hwnd)
            user32.SetForegroundWindow(target_hwnd)
            foreground_verified = cls._window_is_foreground(window)
        except Exception:
            foreground_verified = False
        finally:
            for source_thread, target_thread in reversed(attached_threads):
                try:
                    if not user32.AttachThreadInput(
                        source_thread, target_thread, False,
                    ):
                        detach_succeeded = False
                except Exception:
                    detach_succeeded = False
        return foreground_verified and detach_succeeded

    @classmethod
    def _direct_win32_foreground(cls, window: Any) -> bool:
        """Restore and activate the exact target HWND as a final focus fallback."""
        try:
            hwnd = int(window.handle)
            if hwnd <= 0:
                return False
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.IsWindow.argtypes = [wintypes.HWND]
            user32.IsWindow.restype = wintypes.BOOL
            user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.ShowWindow.restype = wintypes.BOOL
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            user32.SetForegroundWindow.restype = wintypes.BOOL
            target_hwnd = wintypes.HWND(hwnd)
            if not user32.IsWindow(target_hwnd):
                return False
            user32.ShowWindow(target_hwnd, 9)
            if not user32.SetForegroundWindow(target_hwnd):
                return False
            _wait_action_abortable(0.3)
            return cls._window_is_foreground(window)
        except Exception:
            return False

    @staticmethod
    def _wait_for_foreground_window(
        window: Any,
        timeout_seconds: float = _FOREGROUND_ACTIVATION_TIMEOUT_SECONDS,
    ) -> bool:
        deadline = time.monotonic() + timeout_seconds
        while True:
            _check_action_abort()
            try:
                focused = (
                    ComputerController._window_is_foreground(window)
                    and window.has_keyboard_focus()
                )
            except Exception:
                focused = False
            if focused:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _wait_action_abortable(min(0.05, remaining))

    @classmethod
    def _set_uia_focus(
        cls,
        window: Any,
        timeout_seconds: float = _FOREGROUND_ACTIVATION_TIMEOUT_SECONDS,
    ) -> None:
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        last_error: Exception | None = None
        for attempt in range(len(cls._UIA_RETRY_BACKOFF_SECONDS) + 1):
            _check_action_abort()
            try:
                window.set_focus()
            except Exception as exc:
                last_error = exc
            remaining = max(0.0, deadline - time.monotonic())
            if cls._wait_for_foreground_window(window, min(0.1, remaining)):
                return
            cls._force_win32_foreground(window)
            remaining = max(0.0, deadline - time.monotonic())
            if cls._wait_for_foreground_window(window, min(0.1, remaining)):
                return
            if attempt < len(cls._UIA_RETRY_BACKOFF_SECONDS) and remaining > 0:
                _wait_action_abortable(
                    min(cls._UIA_RETRY_BACKOFF_SECONDS[attempt], remaining)
                )
        if cls._direct_win32_foreground(window):
            return
        raise RuntimeError(
            "UI Automation and Win32 could not verify target-window focus."
        ) from last_error

    @staticmethod
    def _escape_send_keys_text(text: str) -> str:
        escaped = {
            "^": "{^}",
            "%": "{%}",
            "+": "{+}",
            "(": "{(}",
            ")": "{)}",
            "~": "{~}",
            "{": "{{}",
            "}": "{}}",
        }
        return "".join(escaped.get(character, character) for character in text)

    def focus_application(
        self,
        name: str,
        *,
        window_handle: int | None = None,
        process_id: int | None = None,
        process_created_at: float | None = None,
        activation_timeout_seconds: float | None = None,
    ) -> str:
        _check_action_abort()
        """Focus one allowlisted window through the Windows UI Automation backend."""
        self.last_focus_failure = None
        normalized = name.strip().casefold() if isinstance(name, str) else ""
        self.last_focus_diagnostics = {"application": normalized or None}
        try:
            self._application_title_pattern(normalized)
            if os.name != "nt":
                raise RuntimeError("UI Automation focus is only available on Windows.")
            window = self._connect_uia_window(
                normalized,
                window_handle=window_handle,
                process_id=process_id,
                process_created_at=process_created_at,
            )
            timeout = (
                self._FOREGROUND_ACTIVATION_TIMEOUT_SECONDS
                if activation_timeout_seconds is None
                else max(0.0, activation_timeout_seconds)
            )
            self._minimize_console_window()
            self._set_uia_focus(window, timeout)
            self.last_focus_diagnostics["verification"] = True
            self.last_focus_diagnostics["final_foreground_matches"] = True
            self._last_focused_application = normalized
            self._last_focused_window_handle = int(window.handle)
            self._last_focused_process_id = int(window.process_id())
            self._last_focused_process_created_at = self._process_created_at(
                self._last_focused_process_id,
            )
            return f"Successfully focused {normalized}."
        except Exception as exc:
            error_message = str(exc)
            if "PROCESS_IDENTITY_MISMATCH" in error_message:
                self.last_focus_failure = "PROCESS_IDENTITY_MISMATCH"
            elif isinstance(exc, ValueError):
                self.last_focus_failure = "INVALID_OWNED_WINDOW_IDENTITY"
            else:
                self.last_focus_failure = (
                    "FOCUS_VERIFICATION_FAILED"
                    if self.last_focus_diagnostics.get("target_found")
                    else "WINDOW_NOT_FOUND"
                )
            self.last_focus_diagnostics["verification"] = False
            self.last_focus_diagnostics["error"] = type(exc).__name__
            return f"Unable to focus {normalized} window: {exc}"

    @staticmethod
    def _pyautogui():
        import pyautogui
        return pyautogui

    @staticmethod
    def _uia_control_is_sensitive(control: Any) -> bool:
        for owner in (
            control,
            getattr(control, "element_info", None),
        ):
            if owner is None:
                continue
            for name in ("is_password", "is_protected", "is_sensitive"):
                try:
                    value = getattr(owner, name, False)
                    if callable(value):
                        value = value()
                except (AttributeError, RuntimeError, TypeError, ValueError, OSError):
                    return True
                if value is True or str(value).strip().casefold() in {
                    "1", "true", "yes", "on",
                }:
                    return True
        try:
            element = getattr(getattr(control, "element_info", None), "element", None)
            if element is not None:
                value = getattr(element, "CurrentIsPassword", False)
                if value is True or str(value).strip().casefold() in {
                    "1", "true", "yes", "on",
                }:
                    return True
            identity_parts = []
            for name in ("friendly_class_name", "control_type", "window_text"):
                value = getattr(control, name, "")
                if not callable(value):
                    identity_parts.append(str(value or ""))
            identity = " ".join(identity_parts).casefold()
        except (AttributeError, RuntimeError, TypeError, ValueError, OSError):
            return True
        return "password" in identity or "passcode" in identity

    def read_uia_text_state(
        self,
        window_handle: int,
        *,
        max_elements: int = 100,
        max_chars: int = 4000,
    ) -> tuple[str, bool]:
        """Read bounded visible text from one already-resolved UIA window."""
        if os.name != "nt" or Application is None:
            raise RuntimeError(
                "UI Automation text observation is only available on Windows."
            )
        if (
            isinstance(window_handle, bool)
            or not isinstance(window_handle, int)
            or window_handle <= 0
        ):
            raise ValueError("A valid UIA window handle is required.")

        app = Application(backend="uia").connect(
            handle=window_handle,
            timeout=self._UIA_CONNECT_TIMEOUT_SECONDS,
        )
        window = app.window(handle=window_handle)
        partial = False
        try:
            controls = window.descendants()
        except Exception:
            controls = []
            partial = True

        parts: list[str] = []
        char_count = 0
        for control in controls[:max_elements]:
            if self._uia_control_is_sensitive(control):
                marker = "[REDACTED]"
                remaining = max_chars - char_count
                if remaining <= 0:
                    partial = True
                    break
                parts.append(marker[:remaining])
                char_count += min(len(marker), remaining)
                continue
            text = ""
            for read_text in (
                lambda control=control: control.window_text(),
                lambda control=control: control.get_value(),
                lambda control=control: control.iface_text.DocumentRange.GetText(-1),
            ):
                try:
                    candidate = read_text()
                except Exception:
                    partial = True
                    continue
                if isinstance(candidate, str) and candidate.strip():
                    text = candidate
                    break
            if not isinstance(text, str) or not text.strip():
                continue
            remaining = max_chars - char_count
            if remaining <= 0:
                partial = True
                break
            bounded_text = (
                scrub_sensitive_text(text.strip(), remaining) or ""
            )
            parts.append(bounded_text)
            char_count += len(bounded_text)
            if len(text.strip()) > len(bounded_text):
                partial = True
                break
        if len(controls) > max_elements:
            partial = True
        return "\n".join(parts), partial

    def type_text(self, text: str) -> None:
        _check_action_abort()
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        if os.name != "nt":
            raise RuntimeError("UI Automation typing is only available on Windows.")
        application = (
            self.last_launched_application or self._last_focused_application
        )
        if application is None:
            raise RuntimeError(
                "No target application is known; refusing to type into the "
                "current foreground window."
            )
        try:
            from pywinauto.findwindows import ElementNotFoundError

            title_pattern = (
                r".*Notepad"
                if application.strip().casefold() == "notepad"
                else self._application_title_pattern(application)
            )
            if (
                self.last_launched_window_handle is not None
                and self.last_launched_process_id is not None
                and self.last_launched_process_created_at is not None
            ):
                main_win = self._connect_uia_window(
                    application,
                    window_handle=self.last_launched_window_handle,
                    process_id=self.last_launched_process_id,
                    process_created_at=self.last_launched_process_created_at,
                )
            elif (
                self._last_focused_window_handle is not None
                and self._last_focused_process_id is not None
                and self._last_focused_process_created_at is not None
            ):
                main_win = self._connect_uia_window(
                    application,
                    window_handle=self._last_focused_window_handle,
                    process_id=self._last_focused_process_id,
                    process_created_at=self._last_focused_process_created_at,
                )
            else:
                main_win = self._connect_uia_window(application)
            if re.fullmatch(
                title_pattern,
                main_win.window_text(),
                flags=re.IGNORECASE,
            ) is None:
                raise RuntimeError(
                    "The connected UIA window title did not match the target."
                )
            self._set_uia_focus(main_win)
            _wait_action_abortable(0.5)
            last_error: Exception | None = None
            keyboard_fallback_attempted = False
            for attempt in range(len(self._UIA_RETRY_BACKOFF_SECONDS) + 1):
                _check_action_abort()
                try:
                    try:
                        target_control = main_win.child_window(
                            control_type="Document",
                        )
                        if not self._wait_for_uia_element(
                            target_control, self._UIA_ELEMENT_TIMEOUT_SECONDS,
                        ):
                            raise TimeoutError(
                                "The UIA Document control did not become ready."
                            )
                    except ElementNotFoundError:
                        target_control = main_win.child_window(
                            control_type="Edit",
                        )
                        if not self._wait_for_uia_element(
                            target_control, self._UIA_ELEMENT_TIMEOUT_SECONDS,
                        ):
                            raise TimeoutError(
                                "The UIA Edit control did not become ready."
                            )
                    try:
                        _check_action_abort()
                        target_control.set_edit_text(text)
                    except Exception as exc:
                        if isinstance(exc, VisualActionAborted):
                            raise
                        _check_action_abort()
                        keyboard_fallback_attempted = True
                        try:
                            _check_action_abort()
                            main_win.type_keys(
                                self._escape_send_keys_text(text),
                                pause=0.05,
                                with_spaces=True,
                                with_tabs=True,
                                with_newlines=True,
                                set_foreground=False,
                            )
                            return
                        except Exception as fallback_error:
                            if isinstance(fallback_error, VisualActionAborted):
                                raise
                            raise RuntimeError(
                                "UIA text setting and keyboard fallback failed."
                            ) from fallback_error
                    return
                except Exception as exc:
                    if isinstance(exc, VisualActionAborted):
                        raise
                    last_error = exc
                    if (
                        keyboard_fallback_attempted
                        or attempt >= len(self._UIA_RETRY_BACKOFF_SECONDS)
                    ):
                        break
                    _wait_action_abortable(self._UIA_RETRY_BACKOFF_SECONDS[attempt])
            raise RuntimeError(
                "The target UIA text control did not become ready for text entry."
            ) from last_error
        except Exception as exc:
            if isinstance(exc, VisualActionAborted):
                raise
            raise RuntimeError(
                f"UI Automation could not set text in the {application} window."
            ) from exc

    def press_key(self, key: str) -> None:
        _check_action_abort()
        self._pyautogui().press(self._normalize_key(key))

    def hotkey(self, *keys: str) -> None:
        _check_action_abort()
        if not keys:
            raise ValueError("at least one key is required")
        self._pyautogui().hotkey(*(self._normalize_key(key) for key in keys))

    def move_mouse(self, x: int, y: int) -> None:
        _check_action_abort()
        self._pyautogui().moveTo(self._coordinate(x), self._coordinate(y))

    def point_at(
        self,
        x: int,
        y: int,
        label: str = "",
        duration_ms: int = 1600,
        mode: str = "pointer",
    ) -> str:
        """Request a visual guide without moving or clicking the system pointer."""
        _check_action_abort()
        x, y = self._coordinate(x), self._coordinate(y)
        if not (0 <= x <= 100_000 and 0 <= y <= 100_000):
            raise ValueError("pointer coordinates must be non-negative and bounded")
        if not isinstance(label, str) or len(label) > 72:
            raise ValueError("label must be text no longer than 72 characters")
        if (
            isinstance(duration_ms, bool)
            or not isinstance(duration_ms, int)
            or not 100 <= duration_ms <= 10_000
        ):
            raise ValueError("duration_ms must be between 100 and 10000")
        if not isinstance(mode, str) or mode not in ("pointer", "highlight"):
            raise ValueError("mode must be 'pointer' or 'highlight'")
        if self._pointer_callback is None:
            raise RuntimeError("The visual pointer overlay is unavailable.")
        if self._pointer_callback(x, y, label, duration_ms, mode) is False:
            raise RuntimeError("The visual pointer overlay rejected the request.")
        return f"Visual guide requested at ({x}, {y}); no click was performed."

    def click(self, x: int | None = None, y: int | None = None, button: str = "left") -> None:
        _check_action_abort()
        if button not in {"left", "middle", "right"}:
            raise ValueError("button must be left, middle, or right")
        if (x is None) != (y is None):
            raise ValueError("x and y must be provided together")
        if x is None:
            self._pyautogui().click(button=button)
        else:
            self._pyautogui().click(self._coordinate(x), self._coordinate(y), button=button)

    def scroll(self, amount: int) -> None:
        _check_action_abort()
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise TypeError("amount must be an integer")
        self._pyautogui().scroll(amount)

    def screenshot(self) -> str:
        _check_action_abort()
        self.screenshot_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        path = self.screenshot_dir / f"screenshot_{timestamp}.png"
        self._pyautogui().screenshot().save(path)
        return str(path)

    @classmethod
    def _normalize_key(cls, key: str) -> str:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("key must be a non-empty string")
        cleaned = key.strip().upper()
        if cleaned in cls._KEY_ALIASES:
            return cls._KEY_ALIASES[cleaned]
        if len(cleaned) == 1 or (cleaned.startswith("F") and cleaned[1:].isdigit()):
            return cleaned.lower()
        raise ValueError(f"Unsupported key: {key}")

    @staticmethod
    def _coordinate(value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("mouse coordinates must be integers")
        return value
