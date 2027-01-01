import json
from types import SimpleNamespace

from actions import computer_control


class FakeUI:
    def __init__(self):
        self.pointer_calls = []

    def show_pointer(self, x, y, label, duration_ms, mode):
        self.pointer_calls.append((x, y, label, duration_ms, mode))
        return True


def test_point_at_resolves_named_target_from_accessibility_and_clamps(monkeypatch):
    ui = FakeUI()
    monkeypatch.setattr(
        computer_control,
        "accessibility_snapshot",
        lambda *args, **kwargs: {
            "ok": True,
            "data": {
                "elements": [{
                    "name": "Start",
                    "control_type": "Button",
                    "bounds": {"x": 2000, "y": -20, "width": 100, "height": 40},
                }],
            },
        },
    )
    monkeypatch.setattr(
        computer_control,
        "pyautogui",
        SimpleNamespace(size=lambda: (1920, 1080)),
    )

    payload = json.loads(computer_control.computer_control(
        {"action": "point_at", "description": "Start button"},
        player=ui,
    ))

    assert payload["success"] is True
    assert payload["point"] == {"x": 1919, "y": 0}
    assert ui.pointer_calls == [
        (1919, 0, "Start button", 1600, "pointer"),
    ]


def test_point_at_uses_bounded_taskbar_fallback_when_uia_has_no_geometry(monkeypatch):
    ui = FakeUI()

    def unavailable_snapshot(*_args, **_kwargs):
        raise RuntimeError("UIA is unavailable")

    monkeypatch.setattr(computer_control, "accessibility_snapshot", unavailable_snapshot)
    monkeypatch.setattr(
        computer_control,
        "pyautogui",
        SimpleNamespace(size=lambda: (1366, 768)),
    )

    payload = json.loads(computer_control.computer_control(
        {"action": "point_at", "target": "taskbar"},
        player=ui,
    ))

    assert payload["success"] is True
    assert payload["point"] == {"x": 683, "y": 744}
    assert ui.pointer_calls == [
        (683, 744, "taskbar", 1600, "pointer"),
    ]


def test_focus_window_uses_oracle_foreground_transition(monkeypatch):
    events = []
    before = object()

    class FakeOracle:
        available = True

        def capture_window_snapshot(self):
            events.append("snapshot")
            return before

        def verify_launch_or_focus(self, snapshot, target, **kwargs):
            events.append(("verify", snapshot, target, kwargs["action"]))
            return SimpleNamespace(
                verified=True,
                method="foreground_transition",
                matched_hwnd=55,
                as_dict=lambda: {
                    "verified": True,
                    "method": "foreground_transition",
                    "matched_hwnd": 55,
                    "matched_title": "Notepad",
                    "matched_process": "notepad.exe",
                    "new_hwnds": [],
                    "elapsed_ms": 5,
                    "reason": "foreground changed",
                },
            )

    monkeypatch.setattr(computer_control, "_get_os", lambda: "windows")
    monkeypatch.setattr(computer_control, "_WINDOW_ORACLE", FakeOracle())
    monkeypatch.setattr(
        computer_control.subprocess,
        "run",
        lambda *_args, **_kwargs: events.append("focus")
        or SimpleNamespace(returncode=0, stderr=b""),
    )

    result = computer_control._focus_window("Notepad")

    assert events == [
        "snapshot",
        "focus",
        ("verify", before, "Notepad", "focus_window"),
    ]
    assert "verified=true" in result


def test_click_element_uses_fresh_table_rectangle_center_and_lazy_click(
    monkeypatch,
):
    clicks = []
    monkeypatch.setattr(
        computer_control,
        "_current_element_table",
        lambda _params: (
            "Notepad",
            {"ok": True},
            [{
                "id": "7",
                "role": "Button",
                "name": "Save",
                "value": "",
                "rect": {"x": 100, "y": 200, "w": 31, "h": 21},
            }],
        ),
    )
    monkeypatch.setattr(
        computer_control,
        "_clamp_to_primary_screen",
        lambda x, y: (x, y),
    )
    monkeypatch.setattr(
        computer_control,
        "_run_visual_action",
        lambda _action, operation, **_kwargs: operation(),
    )
    monkeypatch.setattr(computer_control, "_PYAUTOGUI", True)
    monkeypatch.setattr(
        computer_control,
        "pyautogui",
        SimpleNamespace(click=lambda x, y, **kwargs: clicks.append((x, y, kwargs))),
    )

    result = computer_control.computer_control({"action": "click_element", "id": 7})

    assert "Clicked (115, 210)" in result
    assert clicks == [(115, 210, {"button": "left", "clicks": 1})]
