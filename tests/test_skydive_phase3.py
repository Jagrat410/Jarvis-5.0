import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from ui import GuideOverlay, MainWindow, SkydiveStatePill


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize(
    "state",
    ["idle", "listening", "thinking", "working", "paused", "error", "done"],
)
def test_skydive_pill_accepts_all_states(qt_app, state):
    pill = SkydiveStatePill()
    pill.set_skydive_state(state, "test")
    qt_app.processEvents()
    assert pill._state == state
    assert pill._detail == "test"


def test_guide_overlay_annotations_and_click_through(qt_app):
    overlay = GuideOverlay()

    assert overlay.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    overlay.show_point(100, 200, "target", "#00E5FF", 1800)
    overlay.show_rect(300, 250, 200, 80, "area", "#FFB300", 1800)
    qt_app.processEvents()

    assert len(overlay._annotations) == 2
    assert overlay._annotations[0]["kind"] == "point"
    assert overlay._annotations[1]["kind"] == "rect"

    overlay.clear_annotations()
    qt_app.processEvents()
    assert overlay._annotations == []
    assert not overlay.isVisible()


def test_privacy_log_clears_and_pauses():
    class Signal:
        def __init__(self):
            self.values = []

        def emit(self, *values):
            self.values.append(values)

    fake = type("FakeWindow", (), {})()
    fake._guide_clear_sig = Signal()
    fake._skydive_state_sig = Signal()

    MainWindow._handle_skydive_log(
        fake,
        "[Skydive][PRIVACY] Excluded window skipped",
    )

    assert fake._guide_clear_sig.values == [()]
    assert fake._skydive_state_sig.values == [("paused", "Privacy pause")]
