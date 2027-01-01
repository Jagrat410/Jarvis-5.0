from __future__ import annotations

import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QApplication

import core.gemini as gemini
import core.computer_control as desktop_control
import core.visual_loop as visual_loop
import main
from core.accessibility_bridge import serialize_element_table
from core.privacy import scrub_sensitive_text, scrub_window_title
from core.screen_observer import ObservationStatus, ScreenObservation
from core.working_memory import WorkingMemory
from ui import GuideOverlay, MainWindow


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


def test_foreground_oracle_errors_fail_closed_before_capture_and_live_gate(
    monkeypatch, tmp_path,
):
    oracle = SimpleNamespace(
        foreground_window=Mock(side_effect=OSError("foreground lookup unavailable"))
    )
    monkeypatch.setattr(visual_loop, "_WINDOW_ORACLE", oracle)
    capture = Mock(side_effect=AssertionError("capture must not run"))
    monkeypatch.setattr(visual_loop, "_capture_image", capture)

    reason = visual_loop.foreground_window_exclusion_reason()
    assert reason == "foreground window lookup failed (OSError)"
    assert visual_loop._foreground_window_is_excluded()
    with pytest.raises(visual_loop.ExcludedWindowCapture, match="lookup failed"):
        visual_loop._capture_snapshot(tmp_path / "screen.jpg")
    assert visual_loop.should_send_live_frame(b"frame") is False
    capture.assert_not_called()


def test_private_mode_and_unknown_foreground_block_capture(monkeypatch):
    monkeypatch.setattr(
        visual_loop,
        "_WINDOW_ORACLE",
        SimpleNamespace(foreground_window=Mock(return_value=None)),
    )
    assert visual_loop.foreground_window_exclusion_reason() == (
        "foreground window could not be determined"
    )
    monkeypatch.setenv("JARVIS_PRIVATE_MODE", "true")
    assert visual_loop.foreground_window_exclusion_reason() == (
        "private mode is enabled"
    )
    assert visual_loop.should_send_live_frame(b"frame") is False


def test_password_and_protected_uia_values_are_redacted():
    snapshot = {
        "data": {
            "tree": {
                "role": "window",
                "bounds": {"x": 0, "y": 0, "width": 100, "height": 100},
                "children": [
                    {
                        "role": "Edit",
                        "name": "Password",
                        "is_password": True,
                        "value": "do-not-leak-this",
                        "bounds": {"x": 1, "y": 1, "width": 20, "height": 10},
                    },
                    {
                        "role": "Edit",
                        "name": "Protected",
                        "properties": {"protected": "true"},
                        "text": "another-secret",
                        "bounds": {"x": 1, "y": 20, "width": 20, "height": 10},
                    },
                ],
            }
        }
    }

    table = serialize_element_table(snapshot)

    assert [row["value"] for row in table] == ["", "[REDACTED]", "[REDACTED]"]
    assert "do-not-leak-this" not in repr(table)
    assert "another-secret" not in repr(table)


def test_sensitive_text_and_volatile_titles_are_scrubbed():
    text = scrub_sensitive_text(
        "api_key=abc123 Bearer eyJhbGciOiJIUzI1NiJ9.some.secret"
    )
    title = scrub_window_title(
        r"Report C:\Users\Alice\private.docx - https://example.test/?token=xyz "
        "account=alice@example.test"
    )
    memory_text = WorkingMemory._safe_text("token: top-secret", 200)

    assert "abc123" not in text
    assert "eyJ" not in text
    assert "private.docx" not in title
    assert "example.test" not in title
    assert "alice@example.test" not in title
    assert "top-secret" not in memory_text


def test_working_memory_stores_only_scrubbed_observation_context():
    memory = WorkingMemory(durable_memory=object())
    observation = ScreenObservation(
        timestamp="2026-01-01T00:00:00Z",
        screenshot_path="C:\\Users\\Alice\\secret.png",
        screen_width=100,
        screen_height=100,
        active_window_title="Editor C:\\Users\\Alice\\private.txt api_key=abc",
        active_application="Editor",
        status=ObservationStatus.SUCCESS,
        observation_id="observation-1",
        task_id="task-1",
        step_id=1,
        uia_text_state="session_token=secret-value",
        visible_text="session_token=secret-value",
    )

    memory.update_observation(observation)
    stored = memory.get_observation_for_step(1)

    assert stored.active_window_title == "Editor [PATH] api_key=[REDACTED]"
    assert stored.screenshot_path is None
    assert "secret-value" not in stored.uia_text_state
    assert memory.environment.active_window == stored.active_window_title


def test_screen_observer_uia_reader_suppresses_password_controls(monkeypatch):
    class SensitiveControl:
        is_password = True

        def window_text(self):
            raise AssertionError("password text must never be read")

        def get_value(self):
            raise AssertionError("password value must never be read")

    class OrdinaryControl:
        def window_text(self):
            return "Visible status"

    class Window:
        def descendants(self):
            return [SensitiveControl(), OrdinaryControl()]

    class FakeApplication:
        def __init__(self, backend):
            assert backend == "uia"

        def connect(self, *, handle, timeout):
            assert handle == 200
            assert timeout > 0
            return self

        def window(self, *, handle):
            assert handle == 200
            return Window()

    monkeypatch.setattr(desktop_control.os, "name", "nt")
    monkeypatch.setattr(desktop_control, "Application", FakeApplication)

    text, partial = desktop_control.ComputerController().read_uia_text_state(200)

    assert text == "[REDACTED]\nVisible status"
    assert partial is False


def test_guide_overlay_is_transparent_to_input_and_close_clears_it(qt_app):
    overlay = GuideOverlay()
    assert overlay.windowFlags() & Qt.WindowType.WindowTransparentForInput
    assert overlay.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    overlay._show_point(10, 20, "test", "#00E5FF", 1800)
    assert overlay._annotations
    overlay._clear_annotations()
    overlay.close()
    assert overlay._annotations == []
    assert not overlay._expiry.isActive()


def test_main_window_close_event_tears_down_guide_overlay(qt_app, monkeypatch):
    window = MainWindow("face.png")
    overlay = window.guide_overlay
    overlay._show_point(10, 20, "test", "#00E5FF", 1800)

    window.closeEvent(QCloseEvent())

    assert overlay._annotations == []
    assert not overlay._expiry.isActive()
    monkeypatch.setattr(window, "close", lambda: None)


def test_interrupt_clears_overlay_frames_and_speculative_cache(monkeypatch):
    jarvis = main.JarvisLive.__new__(main.JarvisLive)
    jarvis._loop = None
    jarvis._generation_lock = threading.Lock()
    jarvis._turn_generation = 0
    jarvis._speculative_tasks = set()
    jarvis._speaking_lock = threading.Lock()
    jarvis._is_speaking = False
    jarvis._out_latency = 0.0
    jarvis._tail_until = 0.0
    jarvis._out_level = 0.0
    jarvis._turn_done_event = None
    jarvis.audio_in_queue = None
    jarvis._visemes = SimpleNamespace(reset=Mock())
    jarvis._play_cursor = 0.0
    jarvis._engine = None
    jarvis.ui = SimpleNamespace(
        muted=True,
        set_state=Mock(),
        set_skydive_state=Mock(),
        clear_skydive_annotations=Mock(),
        write_log=Mock(),
    )
    invalidate = Mock()
    clear_buffers = Mock()
    monkeypatch.setattr(gemini, "invalidate_speculative", invalidate)
    monkeypatch.setattr(visual_loop, "request_abort", Mock(return_value=False))
    monkeypatch.setattr(visual_loop, "clear_privacy_buffers", clear_buffers)

    jarvis.interrupt()

    invalidate.assert_called_once_with(1)
    clear_buffers.assert_called_once()
    jarvis.ui.clear_skydive_annotations.assert_called_once()
