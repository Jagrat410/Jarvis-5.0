import ctypes
from ctypes import wintypes

import core.window_oracle as oracle


def _record(hwnd, title, process=""):
    return oracle.WindowRecord(
        hwnd=hwnd,
        title=title,
        class_name="Window",
        process_id=1000 + hwnd,
        process_name=process,
        rect=(0, 0, 640, 480),
    )


def _snapshot(foreground, *records):
    return oracle.WindowSnapshot(
        foreground_hwnd=foreground,
        foreground_title=next(
            (record.title for record in records if record.hwnd == foreground), ""
        ),
        windows={record.hwnd: record for record in records},
    )


def test_new_host_process_window_verifies_uwp_or_pwa_launch(monkeypatch):
    before = _snapshot(10, _record(10, "Desktop"))
    after = _snapshot(
        11,
        _record(10, "Desktop"),
        _record(11, "Gemini", "chrome.exe"),
    )
    monkeypatch.setattr(oracle, "capture_window_snapshot", lambda: after)

    result = oracle.verify_launch_or_focus(before, "Gemini", timeout=0)

    assert result.verified is True
    assert result.method == "new_window"
    assert result.matched_hwnd == 11
    assert result.matched_process == "chrome.exe"
    assert result.new_hwnds == (11,)


def test_capture_ignores_cloaked_and_zero_size_windows():
    import core.window_oracle as module

    user32 = type("User32", (), {})()
    dwmapi = type("DwmApi", (), {})()

    user32.IsWindowVisible = lambda hwnd: True
    user32.GetWindowTextLengthW = lambda hwnd: 4

    def write_text(_hwnd, buffer, _length):
        buffer.value = "Test"
        return 4

    def write_class(_hwnd, buffer, _length):
        buffer.value = "TestWindow"
        return 10

    def write_pid(_hwnd, pointer):
        ctypes.cast(pointer, ctypes.POINTER(wintypes.DWORD))[0] = 1234
        return 1

    def write_rect(hwnd, pointer):
        rect = ctypes.cast(pointer, ctypes.POINTER(wintypes.RECT))[0]
        rect.left = 0
        rect.top = 0
        rect.right = 0 if hwnd == 3 else 400
        rect.bottom = 300
        return True

    def enum_windows(callback, _lparam):
        for hwnd in (1, 2, 3):
            callback(hwnd, 0)
        return True

    def cloaking(hwnd, _attribute, pointer, _size):
        ctypes.cast(pointer, ctypes.POINTER(ctypes.c_int))[0] = 1 if hwnd == 2 else 0
        return 0

    user32.GetWindowTextW = write_text
    user32.GetClassNameW = write_class
    user32.GetWindowThreadProcessId = write_pid
    user32.GetWindowRect = write_rect
    user32.EnumWindows = enum_windows
    user32.GetForegroundWindow = lambda: 1
    dwmapi.DwmGetWindowAttribute = cloaking

    snapshot = module._capture_with_apis(user32, dwmapi)

    assert list(snapshot.windows) == [1]
    assert snapshot.windows[1].title == "Test"


def test_focus_verifies_only_target_foreground_transition(monkeypatch):
    before = _snapshot(10, _record(10, "Desktop"), _record(11, "Gemini"))
    after = _snapshot(11, _record(10, "Desktop"), _record(11, "Gemini"))
    monkeypatch.setattr(oracle, "capture_window_snapshot", lambda: after)

    result = oracle.verify_launch_or_focus(
        before, "Gemini", timeout=0, action="focus_window"
    )

    assert result.verified is True
    assert result.method == "foreground_transition"
    assert result.matched_hwnd == 11


def test_focus_does_not_pass_if_foreground_is_unchanged(monkeypatch):
    before = _snapshot(10, _record(10, "Gemini"))
    monkeypatch.setattr(oracle, "capture_window_snapshot", lambda: before)

    result = oracle.verify_launch_or_focus(
        before, "Gemini", timeout=0.03, poll_interval=0.005, action="focus_window"
    )

    assert result.verified is False
    assert "foreground HWND did not change" in result.reason
    assert result.elapsed_ms >= 0


def test_launch_failure_reports_unverified_after_timeout(monkeypatch):
    before = _snapshot(10, _record(10, "Desktop"))
    monkeypatch.setattr(oracle, "capture_window_snapshot", lambda: before)

    result = oracle.verify_launch_or_focus(
        before, "Gemini", timeout=0.02, poll_interval=0.005
    )

    assert result.verified is False
    assert result.method == "none"
    assert result.new_hwnds == ()
    assert result.reason
