import base64
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from actions import computer_control as computer_action
from core import visual_loop as visual_loop_module
from core.action_gateway import ActionGateway
from core.visual_assertion import verify_visual_transition
from core.visual_loop import (
    VisualExecutionLoop,
    VisualExecutionResult,
    VisualSnapshot,
    begin_abortable_task,
    end_abortable_task,
    request_abort_from_transcript,
)


def _snapshot(path: Path, image, *, text="", title=""):
    image.save(path, format="PNG")
    return VisualSnapshot(
        image=image.copy(),
        encoded=base64.b64encode(path.read_bytes()).decode("ascii"),
        text=text,
        title=title,
    )


def test_visual_loop_captures_before_after_and_verifies_a_change(tmp_path):
    images = [
        Image.new("RGB", (20, 20), "black"),
        Image.new("RGB", (20, 20), "white"),
    ]
    calls = []

    def capture(path):
        image = images.pop(0)
        calls.append(path)
        return _snapshot(path, image)

    actions = []
    loop = VisualExecutionLoop(capture=capture, wait=lambda _seconds: None)
    result = loop.execute(
        lambda: actions.append("clicked") or "Clicked",
        expected_outcome="Dialog opened",
    )

    assert result.verified
    assert result.attempts == 1
    assert [path.name for path in calls] == ["before.jpg", "after.jpg"]
    assert actions == ["clicked"]
    assert all(not path.exists() for path in calls)


def test_live_frame_diff_gate_skips_identical_and_accepts_change():
    gate = VisualExecutionLoop(frame_diff_threshold=0.015)
    black = Image.new("RGB", (32, 32), "black")
    white = Image.new("RGB", (32, 32), "white")

    assert gate.should_send_frame(black)
    assert not gate.should_send_frame(black)
    assert gate.should_send_frame(white)
    gate.resume()
    assert gate.should_send_frame(black)


def test_visual_loop_metadata_surfaces_screen_delta():
    loop = VisualExecutionLoop(wait=lambda _seconds: None)
    loop._last_before_frame = bytes([0]) * 1024
    loop._last_after_frame = bytes([255]) * 1024
    metadata = loop._screen_verification_metadata()

    assert metadata["screen_changed"] is True
    assert metadata["frame_delta"] == 1.0


@pytest.fixture(autouse=True)
def known_safe_foreground(monkeypatch):
    monkeypatch.delenv("JARVIS_PRIVATE_MODE", raising=False)
    monkeypatch.delenv("JARVIS_EXCLUDE_APPS", raising=False)
    monkeypatch.setattr(visual_loop_module, "_SESSION_EXCLUDE_APPS", ())
    monkeypatch.setattr(
        visual_loop_module,
        "_WINDOW_ORACLE",
        SimpleNamespace(
            foreground_window=lambda: SimpleNamespace(
                title="Test window", process_name="test.exe",
            ),
        ),
    )


def test_visual_loop_retries_observation_without_replaying_click(tmp_path):
    images = [Image.new("RGB", (20, 20), "black") for _ in range(4)]
    action_calls = []
    observation_calls = []

    def capture(path):
        observation_calls.append(path)
        return _snapshot(path, images.pop(0))

    loop = VisualExecutionLoop(
        capture=capture,
        wait=lambda _seconds: None,
        attempts=3,
        render_wait=0,
    )
    result = loop.execute(lambda: action_calls.append("click") or "Clicked")

    assert not result.verified
    assert result.attempts == 3
    assert action_calls == ["click"]
    assert [path.name for path in observation_calls] == [
        "before.jpg", "after.jpg", "after.jpg", "after.jpg",
    ]
    assert all(not path.exists() for path in observation_calls)
    assert "not replayed" in result.reason


def test_visual_loop_retries_only_explicitly_repeat_safe_actions():
    images = [Image.new("RGB", (20, 20), "black") for _ in range(4)]
    action_calls = []

    def capture(path):
        return _snapshot(path, images.pop(0))

    loop = VisualExecutionLoop(
        capture=capture,
        wait=lambda _seconds: None,
        attempts=3,
        render_wait=0,
    )
    result = loop.execute(
        lambda: action_calls.append("replace-field") or "Typed",
        retry_safe=True,
    )

    assert not result.verified
    assert action_calls == ["replace-field", "replace-field", "replace-field"]
    assert "repeat-safe action was retried" in result.reason


def test_visual_loop_stops_on_detected_error_modal(tmp_path):
    images = [
        Image.new("RGB", (20, 20), "black"),
        Image.new("RGB", (20, 20), "white"),
    ]
    calls = []

    def capture(path):
        return _snapshot(
            path,
            images.pop(0),
            text="Unexpected error",
        )

    loop = VisualExecutionLoop(capture=capture, wait=lambda _seconds: None)
    result = loop.execute(lambda: calls.append("click") or "Clicked")

    assert result.modal_detected
    assert not result.verified
    assert calls == ["click"]


def test_visual_loop_does_not_execute_without_pre_action_capture():
    calls = []

    def failed_capture(_path):
        raise OSError("screen unavailable")

    loop = VisualExecutionLoop(capture=failed_capture, wait=lambda _seconds: None)
    result = loop.execute(lambda: calls.append("click") or "Clicked")

    assert not result.verified
    assert result.attempts == 0
    assert calls == []


def test_visual_loop_allows_explicit_structural_fallback_after_capture_failure():
    calls = []

    def failed_capture(_path):
        raise OSError("screen unavailable")

    loop = VisualExecutionLoop(capture=failed_capture, wait=lambda _seconds: None)
    result = loop.execute(
        lambda: calls.append("uia") or '{"ok": true}',
        allow_without_capture=True,
    )

    assert calls == ["uia"]
    assert result.action_result == '{"ok": true}'
    assert not result.verified
    assert result.attempts == 0
    assert "structural/oracle evidence" in result.reason


def test_visual_loop_abort_still_short_circuits_before_capture_or_action():
    event = begin_abortable_task()
    captures = []
    actions = []
    event.set()
    try:
        loop = VisualExecutionLoop(
            capture=lambda _path: captures.append("capture"),
            wait=lambda _seconds: None,
        )
        result = loop.execute(
            lambda: actions.append("input"),
            allow_without_capture=True,
        )
    finally:
        end_abortable_task()

    assert result.aborted
    assert captures == []
    assert actions == []


def test_capture_snapshot_downsizes_and_encodes_jpeg(monkeypatch, tmp_path):
    screenshot = Image.new("RGB", (2400, 1600), "blue")
    monkeypatch.setattr(visual_loop_module, "_capture_image", lambda: screenshot)
    monkeypatch.setattr(visual_loop_module, "_image_text", lambda _image: "")
    monkeypatch.setattr(visual_loop_module, "_active_title", lambda: "Test")
    monkeypatch.setattr(
        visual_loop_module,
        "_WINDOW_ORACLE",
        SimpleNamespace(
            foreground_window=lambda: SimpleNamespace(
                title="Test", process_name="test.exe",
            ),
        ),
    )
    destination = tmp_path / "capture.jpg"

    snapshot = visual_loop_module._capture_snapshot(destination)

    assert snapshot.image.size == (1200, 800)
    assert base64.b64decode(snapshot.encoded).startswith(b"\xff\xd8")
    assert not destination.exists()
    assert visual_loop_module._CAPTURE_FRAME_RING.snapshot()[-1] == base64.b64decode(
        snapshot.encoded
    )


def test_visual_assertion_can_confirm_new_expected_text(monkeypatch):
    before = Image.new("RGB", (20, 20), "black")
    after = Image.new("RGB", (20, 20), "white")
    monkeypatch.setattr(
        "core.visual_assertion._ocr_text",
        lambda image: "Submit complete" if image.getpixel((0, 0)) == (255, 255, 255) else "",
    )
    monkeypatch.setattr("core.visual_assertion._active_window_title", lambda: "")

    result = verify_visual_transition(before, after, "Submit complete")

    assert result["verified"]
    assert result["reason"] == "expected text is visible after the action"


def test_computer_control_click_is_routed_through_visual_wrapper(monkeypatch):
    seen = {}

    class FakeLoop:
        def execute(
            self,
            operation,
            *,
            expected_outcome="",
            retry_safe=False,
            **_kwargs,
        ):
            seen["expected_outcome"] = expected_outcome
            seen["target_to_dismiss"] = _kwargs.get("target_to_dismiss")
            seen["operation_result"] = operation()
            return VisualExecutionResult(
                action_result=seen["operation_result"],
                verified=True,
                attempts=1,
                modal_detected=False,
                reason="click result visible",
            )

    monkeypatch.setattr(computer_action, "_VISUAL_EXECUTION_LOOP", FakeLoop())
    monkeypatch.setattr(
        computer_action,
        "_screen_find_details",
        lambda _description: (4, 9, (10, 20), (10, 20), "uia"),
    )
    monkeypatch.setattr(
        computer_action, "_click",
        lambda *args, **_kwargs: "clicked",
    )

    result = computer_action.computer_control({
        "action": "screen_click",
        "description": "Open menu",
        "expected_outcome": "Menu opened",
    })

    assert seen == {
        "expected_outcome": "Menu opened",
        "target_to_dismiss": "Open menu",
        "operation_result": "clicked",
    }
    assert "Visual verification passed" in result


def test_screen_click_maps_screenshot_coordinates_and_logs_dpi_dimensions(
    monkeypatch,
    capsys,
):
    seen = {}

    class FakeLoop:
        def execute(self, operation, **kwargs):
            seen["target_to_dismiss"] = kwargs.get("target_to_dismiss")
            seen["operation_result"] = operation()
            return VisualExecutionResult(
                action_result=seen["operation_result"],
                verified=False,
                attempts=1,
                modal_detected=False,
                reason="target dismissal was not confirmed",
            )

    monkeypatch.setattr(computer_action, "_VISUAL_EXECUTION_LOOP", FakeLoop())
    monkeypatch.setattr(
        computer_action,
        "_screen_find_details",
        lambda _description: (
            100,
            50,
            (200, 100),
            (100, 50),
            "vision_screenshot",
        ),
    )
    clicks = []
    monkeypatch.setattr(
        computer_action,
        "_click",
        lambda x, y: clicks.append((x, y)) or "clicked",
    )

    result = computer_action.computer_control({
        "action": "screen_click",
        "description": "Restore pages",
    })

    output = capsys.readouterr().out
    assert clicks == [(50, 25)]
    assert seen["target_to_dismiss"] == "Restore pages"
    assert "raw_x=100, raw_y=50, mapped_x=50, mapped_y=25" in output
    assert "screen_w=100, screen_h=50, source=vision_screenshot" in output
    assert "Visual verification failed" in result


def test_visual_loop_screen_click_needs_target_dismissal_evidence(tmp_path):
    images = [
        Image.new("RGB", (20, 20), "black"),
        Image.new("RGB", (20, 20), "white"),
    ]

    def capture(path):
        image = images.pop(0)
        text = "Restore pages" if path.name == "before.jpg" else "Bookmarks"
        return _snapshot(path, image, text=text)

    loop = VisualExecutionLoop(
        capture=capture,
        wait=lambda _seconds: None,
        attempts=1,
        render_wait=0,
    )
    result = loop.execute(
        lambda: "Clicked Restore pages",
        expected_outcome="Restore pages",
        target_to_dismiss="Restore pages",
    )

    assert result.verified
    assert result.reason == "target text was visible before the click and absent afterward"


@pytest.mark.parametrize(
    ("before_text", "after_text"),
    [
        ("Restore pages", "Restore pages"),
        ("Different bubble", "Bookmarks"),
    ],
)
def test_visual_loop_does_not_verify_unrelated_delta_or_unconfirmed_target(
    tmp_path,
    before_text,
    after_text,
):
    images = [
        Image.new("RGB", (20, 20), "black"),
        Image.new("RGB", (20, 20), "white"),
    ]

    def capture(path):
        image = images.pop(0)
        text = before_text if path.name == "before.jpg" else after_text
        return _snapshot(path, image, text=text)

    loop = VisualExecutionLoop(
        capture=capture,
        wait=lambda _seconds: None,
        attempts=1,
        render_wait=0,
    )
    result = loop.execute(
        lambda: "Clicked Restore pages",
        expected_outcome="Restore pages",
        target_to_dismiss="Restore pages",
    )

    assert not result.verified
    assert result.reason.startswith(
        "target dismissal was not confirmed by before/after text evidence"
    )


@pytest.mark.parametrize(
    ("action", "result_payload"),
    [
        ("uia_click", {"ok": True, "status": "accepted", "command": "click"}),
        ("uia_type", {"ok": True, "status": "accepted", "command": "type"}),
    ],
)
def test_structural_uia_success_survives_visual_capture_failure(
    monkeypatch,
    action,
    result_payload,
):
    import json

    def failed_capture(_path):
        raise OSError("screen unavailable")

    monkeypatch.setattr(
        computer_action,
        "_VISUAL_EXECUTION_LOOP",
        VisualExecutionLoop(capture=failed_capture, wait=lambda _seconds: None),
    )
    monkeypatch.setattr(
        computer_action,
        "accessibility_snapshot",
        lambda *_args, **_kwargs: {"ok": True, "data": {}},
    )
    monkeypatch.setattr(
        computer_action,
        "accessibility_click",
        lambda *_args, **_kwargs: dict(result_payload),
    )
    monkeypatch.setattr(
        computer_action,
        "accessibility_type",
        lambda *_args, **_kwargs: dict(result_payload),
    )
    spoken = []

    params = {
        "action": action,
        "app_name": "Notepad",
        "ref": "snapshot-ref",
    }
    if action == "uia_type":
        params["text"] = "hello"
    response = computer_action.computer_control(params, speak=spoken.append)
    payload = json.loads(response)

    assert payload["ok"] is True
    assert payload["status"] == "accepted"
    assert payload["visual_verification"]["verified"] is False
    assert spoken == []


@pytest.mark.parametrize("action_name", ["scroll", "press"])
def test_unverified_input_logs_diagnostic_without_tts(monkeypatch, action_name):
    logs = []
    spoken = []

    class FakeLoop:
        def execute(self, operation, **_kwargs):
            return VisualExecutionResult(
                action_result="input sent",
                verified=False,
                attempts=3,
                modal_detected=False,
                reason="no visible transition",
            )

    monkeypatch.setattr(computer_action, "_VISUAL_EXECUTION_LOOP", FakeLoop())
    player = type("Player", (), {"write_log": lambda _self, message: logs.append(message)})()

    result = computer_action._run_visual_action(
        action_name,
        lambda: "input sent",
        player=player,
        speak=spoken.append,
    )

    assert "Visual verification failed" in result
    assert len(logs) == 1
    assert "no visible transition" in logs[0]
    assert "attempts=3" in logs[0]
    assert spoken == []


def test_modal_result_is_logged_and_spoken(monkeypatch):
    logs = []
    spoken = []

    class FakeLoop:
        def execute(self, operation, **_kwargs):
            return VisualExecutionResult(
                action_result="clicked",
                verified=False,
                attempts=1,
                modal_detected=True,
                reason="warning dialog detected",
            )

    monkeypatch.setattr(computer_action, "_VISUAL_EXECUTION_LOOP", FakeLoop())
    player = type("Player", (), {"write_log": lambda _self, message: logs.append(message)})()

    computer_action._run_visual_action(
        "click",
        lambda: "clicked",
        player=player,
        speak=spoken.append,
    )

    assert len(logs) == 1
    assert "warning dialog detected" in logs[0]
    assert len(spoken) == 1
    assert "error dialog" in spoken[0]


def test_computer_control_abort_short_circuits_before_action(monkeypatch):
    actions = []
    spoken = []
    event = begin_abortable_task()
    event.set()
    try:
        monkeypatch.setattr(
            computer_action,
            "_VISUAL_EXECUTION_LOOP",
            VisualExecutionLoop(
                capture=lambda _path: (_ for _ in ()).throw(
                    AssertionError("capture must not run after abort")
                ),
                wait=lambda _seconds: None,
            ),
        )
        result = computer_action._run_visual_action(
            "scroll",
            lambda: actions.append("input") or "sent",
            speak=spoken.append,
        )
    finally:
        end_abortable_task()

    assert actions == []
    assert '"aborted": true' in result
    assert len(spoken) == 1


def test_visual_loop_abort_during_bounded_wait_prevents_next_observation():
    event = begin_abortable_task()
    captures = []
    actions = []

    def capture(path):
        captures.append(path.name)
        return _snapshot(path, Image.new("RGB", (20, 20), "black"))

    def stop_during_wait(_seconds):
        event.set()

    try:
        loop = VisualExecutionLoop(
            capture=capture,
            wait=stop_during_wait,
            render_wait=0.1,
        )
        result = loop.execute(lambda: actions.append("input") or "sent")
    finally:
        end_abortable_task()

    assert result.aborted
    assert not result.verified
    assert captures == ["before.jpg"]
    assert actions == ["input"]


def test_execute_sequence_narrates_and_stops_after_unverified_step():
    executed = []
    narrated = []

    class FakeExecutor:
        def execute(self, action):
            executed.append(action.action)
            return {"success": True, "message": "sent"}

    class FakeLoop:
        calls = 0

        def execute(self, action, *, abort, on_status, **_kwargs):
            self.calls += 1
            on_status("Observing current screen.")
            action()
            on_status("Verification failed.")
            return VisualExecutionResult(
                action_result="sent",
                verified=False,
                attempts=1,
                modal_detected=False,
                reason="no visible state change",
            )

    gateway = ActionGateway(executor=FakeExecutor())
    result = gateway.execute_sequence(
        [
            {"action": "move_mouse", "x": 20, "y": 30},
            {"action": "scroll", "amount": 1},
        ],
        on_status=narrated.append,
        visual_loop=FakeLoop(),
    )

    assert result["status"] == "unverified"
    assert result["completed_steps"] == 0
    assert executed == ["move_mouse"]
    assert any("Step 1/2: Observing current screen." in line for line in narrated)


def test_execute_sequence_cancellation_is_explicit_and_blocks_next_action():
    executed = []

    class FakeExecutor:
        def execute(self, action):
            executed.append(action.action)
            return {"success": True, "message": "sent"}

    class FakeLoop:
        calls = 0

        def execute(self, action, *, abort, **_kwargs):
            self.calls += 1
            action()
            if self.calls == 1:
                abort.set()
            return VisualExecutionResult(
                action_result="sent",
                verified=True,
                attempts=1,
                modal_detected=False,
                reason="state changed",
            )

    result = ActionGateway(executor=FakeExecutor()).execute_sequence(
        [
            {"action": "move_mouse", "x": 20, "y": 30},
            {"action": "scroll", "amount": 1},
        ],
        visual_loop=FakeLoop(),
    )

    assert result["status"] == "aborted"
    assert result["aborted"] is True
    assert result["verified"] is False
    assert result["completed_steps"] == 1
    assert executed == ["move_mouse"]


def test_execute_sequence_preserves_confirmation_gate():
    executed = []

    class FakeExecutor:
        def execute(self, action):
            executed.append(action.action)
            return {"success": True, "message": "sent"}

    class FakeLoop:
        def execute(self, action, **_kwargs):
            action()
            return VisualExecutionResult(
                action_result="not sent",
                verified=True,
                attempts=1,
                modal_detected=False,
                reason="unchanged",
            )

    result = ActionGateway(executor=FakeExecutor()).execute_sequence(
        [
            {"action": "click", "x": 10, "y": 10, "button": "left"},
            {"action": "move_mouse", "x": 20, "y": 30},
        ],
        visual_loop=FakeLoop(),
    )

    assert result["status"] == "requires_confirmation"
    assert executed == []


def test_voice_stop_phrases_only_abort_during_active_computer_task():
    assert not request_abort_from_transcript("please stop")
    event = begin_abortable_task()
    try:
        assert request_abort_from_transcript("Jarvis, stop now!")
        assert event.is_set()
        assert not request_abort_from_transcript("please stop")
    finally:
        end_abortable_task()


def test_computer_control_returns_aborted_without_delivering_input():
    event = begin_abortable_task()
    event.set()
    try:
        result = computer_action.computer_control({"action": "click", "x": 1, "y": 2})
    finally:
        end_abortable_task()

    import json

    payload = json.loads(result)
    assert payload["status"] == "aborted"
    assert payload["verified"] is False
