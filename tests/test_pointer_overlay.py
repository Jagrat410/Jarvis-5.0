import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from actions import computer_control as computer_action
from core.visual_loop import (
    begin_abortable_task,
    end_abortable_task,
    register_abort_callback,
    request_abort,
    unregister_abort_callback,
)
from ui import _PointerOverlay


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


def test_pointer_overlay_is_click_through_and_cleans_up(qt_app):
    overlay = _PointerOverlay()
    overlay.show_target(120, 240, "Search", 1200, "pointer")
    qt_app.processEvents()

    flags = overlay.windowFlags()
    assert flags & Qt.WindowType.WindowTransparentForInput
    assert flags & Qt.WindowType.WindowStaysOnTopHint
    assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    assert overlay.target == (120, 240)
    assert overlay.mode == "pointer"
    assert overlay.isVisible()
    assert overlay._hide_timer.isActive()

    overlay._hide_timer.timeout.emit()
    qt_app.processEvents()
    assert overlay.target is None
    assert not overlay.isVisible()
    assert not overlay._hide_timer.isActive()
    overlay.close()


def test_pointer_overlay_clears_when_abort_event_is_set(qt_app):
    event = begin_abortable_task()
    overlay = _PointerOverlay()
    try:
        overlay.show_target(35, 65, "Cancel", 1200, "highlight")
        qt_app.processEvents()
        event.set()

        overlay._clear_if_aborted()

        assert overlay.target is None
        assert not overlay.isVisible()
    finally:
        overlay.close()
        end_abortable_task()


def test_abort_request_clears_registered_overlay_callback(qt_app):
    begin_abortable_task()
    overlay = _PointerOverlay()
    overlay.show_target(80, 90, "Target")
    token = register_abort_callback(overlay.clear)
    try:
        assert request_abort()
        assert overlay.target is None
        assert not overlay.isVisible()
    finally:
        unregister_abort_callback(token)
        overlay.close()
        end_abortable_task()


def test_point_at_is_non_clicking_and_uses_action_gateway():
    pointer_calls = []
    click_calls = []

    class FakeUI:
        def show_pointer(self, x, y, label, duration_ms, mode):
            pointer_calls.append((x, y, label, duration_ms, mode))
            return True

    result = computer_action.computer_control(
        {
            "action": "point_at",
            "x": 180,
            "y": 260,
            "label": "Save",
            "duration_ms": 900,
        },
        player=FakeUI(),
    )
    payload = json.loads(result)

    assert payload["success"] is True
    assert payload["status"] == "guide_requested"
    assert payload["guide_requested"] is True
    assert payload["clicked"] is False
    assert payload["verification"] == "not_applicable"
    assert pointer_calls == [(180, 260, "Save", 900, "pointer")]
    assert click_calls == []


def test_point_at_reports_overlay_failure_separately_from_a_guide_request():
    payload = json.loads(computer_action.computer_control({
        "action": "point_at",
        "x": 180,
        "y": 260,
    }))

    assert payload["success"] is False
    assert payload["status"] == "unavailable"
    assert payload["guide_requested"] is False
    assert payload["clicked"] is False
    assert payload["verified"] is False


def test_grounded_screen_click_does_not_show_pointer_unless_highlight_is_requested(monkeypatch):
    pointer_calls = []
    click_calls = []

    class FakeUI:
        def show_pointer(self, *args):
            pointer_calls.append(args)
            return True

    class VerifiedLoop:
        def execute(self, operation, **_kwargs):
            from core.visual_loop import VisualExecutionResult

            return VisualExecutionResult(
                action_result=operation(),
                verified=True,
                attempts=1,
                modal_detected=False,
                reason="click routed",
            )

    monkeypatch.setattr(computer_action, "_VISUAL_EXECUTION_LOOP", VerifiedLoop())
    monkeypatch.setattr(
        computer_action,
        "_screen_find_details",
        lambda _description: (16, 24, (1920, 1080), (1920, 1080), "uia"),
    )
    monkeypatch.setattr(computer_action.abort_event, "wait", lambda _seconds: False)
    monkeypatch.setattr(
        computer_action,
        "_click",
        lambda *args, **kwargs: click_calls.append(
            args or (kwargs["x"], kwargs["y"], "left", 1)
        ) or "clicked",
    )

    computer_action.computer_control(
        {"action": "screen_click", "description": "Open settings"},
        player=FakeUI(),
    )

    assert click_calls == [(16, 24, "left", 1)]
    assert pointer_calls == []


def test_optional_preclick_highlight_is_visual_only_and_precedes_click(monkeypatch):
    events = []

    class FakeUI:
        def show_pointer(self, *args):
            events.append(("guide", args))
            return True

    class VerifiedLoop:
        def execute(self, operation, **_kwargs):
            from core.visual_loop import VisualExecutionResult

            return VisualExecutionResult(
                action_result=operation(),
                verified=True,
                attempts=1,
                modal_detected=False,
                reason="click routed",
            )

    monkeypatch.setattr(computer_action, "_VISUAL_EXECUTION_LOOP", VerifiedLoop())
    monkeypatch.setattr(
        computer_action,
        "_screen_find_details",
        lambda _description: (44, 55, (1920, 1080), (1920, 1080), "uia"),
    )
    monkeypatch.setattr(
        computer_action,
        "_click",
        lambda *args, **kwargs: events.append(
            ("click", args or (kwargs["x"], kwargs["y"], "left", 1))
        ) or "clicked",
    )
    monkeypatch.setattr(computer_action.abort_event, "wait", lambda _seconds: False)

    computer_action.computer_control(
        {
            "action": "screen_click",
            "description": "Open panel",
            "highlight_before_click": True,
            "highlight_label": "Confirm",
        },
        player=FakeUI(),
    )

    assert events == [
        ("guide", (44, 55, "Confirm", 300, "highlight")),
        ("click", (44, 55, "left", 1)),
    ]
