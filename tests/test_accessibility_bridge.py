import json
import subprocess

import pytest

from actions import computer_control as computer_control_action
from core.accessibility_bridge import (
    AccessibilityBridge,
    serialize_element_table,
)
from core.coordinate_space import normalize_uia_rect


def _completed(envelope, returncode=0):
    return subprocess.CompletedProcess(
        args=[],
        returncode=returncode,
        stdout=json.dumps(envelope),
        stderr="",
    )


def test_snapshot_uses_app_interactive_json_protocol(monkeypatch):
    calls = []
    bridge = AccessibilityBridge(executable="agent-desktop")

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return _completed({
            "version": "2.6",
            "ok": True,
            "command": "snapshot",
            "data": {"snapshot_id": "s1", "tree": {"role": "window"}},
        })

    monkeypatch.setattr("core.accessibility_bridge.subprocess.run", run)

    result = bridge.snapshot("Notepad", window_id="w-1")

    assert result["data"]["snapshot_id"] == "s1"
    assert calls[0][0] == [
        "agent-desktop", "snapshot", "--app", "Notepad",
        "-i", "--window-id", "w-1",
    ]
    assert calls[0][1]["shell"] is False


def test_snapshot_accepts_a_short_verification_deadline(monkeypatch):
    calls = []
    bridge = AccessibilityBridge(executable="agent-desktop")

    def run(args, **kwargs):
        calls.append(kwargs)
        return _completed({
            "version": "2.6",
            "ok": True,
            "command": "snapshot",
            "data": {"snapshot_id": "s1", "tree": {"role": "window"}},
        })

    monkeypatch.setattr("core.accessibility_bridge.subprocess.run", run)
    bridge.snapshot("Chrome", timeout=1.5)

    assert calls[0]["timeout"] == 1.5


def test_snapshot_timeout_returns_a_bounded_degraded_fallback(monkeypatch):
    observed = {}
    bridge = AccessibilityBridge(executable="agent-desktop")

    def run(_args, **kwargs):
        observed.update(kwargs)
        raise subprocess.TimeoutExpired("agent-desktop", kwargs["timeout"])

    monkeypatch.setattr("core.accessibility_bridge.subprocess.run", run)

    result = bridge.snapshot("Gemini", timeout=10)

    assert observed["timeout"] == 1.5
    assert result["ok"] is False
    assert result["status"] == "degraded"
    assert result["error"]["code"] == "UIA_TIMEOUT"
    assert result["data"]["fallback"]["usable"] is True
    assert "foreground_window" in result["data"]["fallback"]["checks"]


def test_click_is_followed_by_fresh_snapshot_for_observation(monkeypatch):
    calls = []
    responses = iter([
        _completed({
            "version": "2.6",
            "ok": True,
            "command": "click",
            "data": {
                "action": "click",
                "disposition": {
                    "delivery": "delivered_unverified",
                    "retry": "unsafe",
                },
            },
        }),
        _completed({
            "version": "2.6",
            "ok": True,
            "command": "snapshot",
            "data": {
                "snapshot_id": "s2",
                "complete": True,
                "tree": {"role": "window", "name": "updated"},
            },
        }),
    ])
    bridge = AccessibilityBridge(executable="agent-desktop")

    def run(args, **kwargs):
        calls.append(args)
        return next(responses)

    monkeypatch.setattr("core.accessibility_bridge.subprocess.run", run)

    result = bridge.click_and_observe("Notepad", "@s1:e4")

    assert result["ok"] is True
    assert result["verification_snapshot"]["data"]["snapshot_id"] == "s2"
    assert calls == [
        ["agent-desktop", "click", "@s1:e4"],
        [
            "agent-desktop", "snapshot", "--app", "Notepad",
            "-i",
        ],
    ]


def test_failed_post_action_snapshot_is_not_reported_as_success(monkeypatch):
    responses = iter([
        _completed({
            "version": "2.6",
            "ok": True,
            "command": "click",
            "data": {"action": "click"},
        }),
        _completed({
            "version": "2.6",
            "ok": False,
            "command": "snapshot",
            "error": {"code": "WINDOW_NOT_FOUND", "message": "window closed"},
        }),
    ])
    bridge = AccessibilityBridge(executable="agent-desktop")
    monkeypatch.setattr(
        "core.accessibility_bridge.subprocess.run",
        lambda *args, **kwargs: next(responses),
    )

    result = bridge.click_and_observe("Notepad", "@s1:e4")

    assert result["ok"] is False
    assert result["error"]["code"] == "POST_ACTION_OBSERVATION_FAILED"
    assert "window closed" in result["error"]["message"]


@pytest.mark.parametrize("error_code", ["STALE_REF", "AMBIGUOUS_TARGET"])
def test_stale_or_ambiguous_ref_refreshes_without_replaying_action(
    monkeypatch, error_code,
):
    calls = []
    responses = iter([
        _completed({
            "version": "2.6",
            "ok": False,
            "command": "click",
            "error": {
                "code": error_code,
                "message": "ref needs a fresh observation",
                "disposition": {"delivery": "not_delivered", "retry": "safe"},
            },
        }, returncode=1),
        _completed({
            "version": "2.6",
            "ok": True,
            "command": "snapshot",
            "data": {"snapshot_id": "s2", "tree": {"role": "window"}},
        }),
    ])
    bridge = AccessibilityBridge(executable="agent-desktop")

    def run(args, **kwargs):
        calls.append(args)
        return next(responses)

    monkeypatch.setattr("core.accessibility_bridge.subprocess.run", run)

    result = bridge.click_and_observe("Notepad", "@s1:e4")

    assert result["ok"] is False
    assert result["error"]["code"] == error_code
    assert result["fresh_snapshot"]["data"]["snapshot_id"] == "s2"
    assert sum(command[1] == "click" for command in calls) == 1
    assert sum(command[1] == "snapshot" for command in calls) == 1


def test_unstructured_action_error_does_not_break_stale_ref_handling(monkeypatch):
    responses = iter([
        _completed({
            "version": "2.6",
            "ok": False,
            "command": "click",
            "error": "unexpected CLI error",
        }, returncode=1),
    ])
    bridge = AccessibilityBridge(executable="agent-desktop")
    monkeypatch.setattr(
        "core.accessibility_bridge.subprocess.run",
        lambda *args, **kwargs: next(responses),
    )

    result = bridge.click_and_observe("Notepad", "@s1:e4")

    assert result["ok"] is False
    assert result["error"] == "unexpected CLI error"


def test_type_uses_stdin_and_observes_afterward(monkeypatch):
    calls = []
    responses = iter([
        _completed({
            "version": "2.6",
            "ok": True,
            "command": "type",
            "data": {"action": "type"},
        }),
        _completed({
            "version": "2.6",
            "ok": True,
            "command": "snapshot",
            "data": {"snapshot_id": "s2", "tree": {"role": "window"}},
        }),
    ])
    bridge = AccessibilityBridge(executable="agent-desktop")

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return next(responses)

    monkeypatch.setattr("core.accessibility_bridge.subprocess.run", run)

    result = bridge.type_and_observe("Notepad", "@s1:e2", "sensitive text")

    assert result["ok"]
    assert calls[0][0] == ["agent-desktop", "type", "@s1:e2", "--stdin"]
    assert calls[0][1]["input"] == "sensitive text"
    assert calls[0][1]["capture_output"] is True


def test_invalid_ref_is_rejected_before_cli_call(monkeypatch):
    bridge = AccessibilityBridge(executable="agent-desktop")
    monkeypatch.setattr(
        "core.accessibility_bridge.subprocess.run",
        lambda *args, **kwargs: pytest.fail("CLI should not run"),
    )

    with pytest.raises(ValueError, match="snapshot-qualified"):
        bridge.click_and_observe("Notepad", "@e3")


def test_unavailable_cli_reports_installation_requirement(monkeypatch):
    monkeypatch.setattr("core.accessibility_bridge.shutil.which", lambda _: None)
    bridge = AccessibilityBridge()

    result = bridge.snapshot("Notepad")

    assert result["ok"] is False
    assert result["status"] == "degraded"
    assert result["error"]["code"] == "UIA_UNAVAILABLE"
    assert "not installed" in result["error"]["message"]
    assert result["data"]["fallback"]["usable"] is True


def test_computer_control_exposes_structural_snapshot_action(monkeypatch):
    expected = {
        "version": "2.6",
        "ok": True,
        "command": "snapshot",
        "data": {"snapshot_id": "s1"},
    }
    monkeypatch.setattr(
        computer_control_action,
        "accessibility_snapshot",
        lambda app_name, window_id=None: expected,
    )

    result = computer_control_action.computer_control({
        "action": "uia_snapshot",
        "app_name": "Notepad",
    })

    assert json.loads(result) == expected


def test_computer_control_snapshot_adds_element_table_without_replacing_tree(monkeypatch):
    expected = {
        "version": "2.6",
        "ok": True,
        "command": "snapshot",
        "data": {
            "snapshot_id": "s1",
            "tree": {
                "role": "window",
                "name": "Notepad",
                "bounds": {"x": 0, "y": 0, "width": 500, "height": 400},
                "children": [{
                    "role": "Button",
                    "name": "Save",
                    "value": "Enabled",
                    "bounds": {"x": 20, "y": 30, "width": 40, "height": 20},
                }],
            },
        },
    }
    monkeypatch.setattr(
        computer_control_action,
        "_foreground_window_details",
        lambda: ("Notepad", (100, 200, 600, 600)),
    )
    monkeypatch.setattr(
        computer_control_action,
        "accessibility_snapshot",
        lambda app_name, window_id=None: expected,
    )

    result = json.loads(computer_control_action.computer_control({
        "action": "uia_snapshot",
        "app_name": "Notepad",
    }))

    assert result["data"]["tree"] == expected["data"]["tree"]
    assert result["element_table"][1] == {
        "id": "2",
        "role": "Button",
        "name": "Save",
        "value": "Enabled",
        "rect": {"x": 120, "y": 230, "w": 40, "h": 20},
    }


def test_computer_control_redacts_structural_type_text_from_logs(
    monkeypatch, capsys,
):
    expected = {"ok": True, "verification_snapshot": {"ok": True}}

    class VerifiedVisualLoop:
        def execute(
            self,
            operation,
            *,
            expected_outcome="",
            retry_safe=False,
            **_kwargs,
        ):
            from core.visual_loop import VisualExecutionResult

            return VisualExecutionResult(
                action_result=operation(),
                verified=True,
                attempts=1,
                modal_detected=False,
                reason="visible state changed",
            )

    monkeypatch.setattr(
        computer_control_action,
        "_VISUAL_EXECUTION_LOOP",
        VerifiedVisualLoop(),
    )
    monkeypatch.setattr(
        computer_control_action,
        "accessibility_type",
        lambda app_name, ref, text, window_id=None: expected,
    )

    result = computer_control_action.computer_control({
        "action": "uia_type",
        "app_name": "Notepad",
        "ref": "@s1:e1",
        "text": "private text",
    })

    assert json.loads(result) == {
        **expected,
        "visual_verification": {
            "verified": True,
            "attempts": 1,
            "modal_detected": False,
            "reason": "visible state changed",
        },
    }
    assert "private text" not in capsys.readouterr().out


def test_element_table_serializes_accessible_fields_and_normalizes_window_rect():
    snapshot = {
        "data": {
            "tree": {
                "role": "window",
                "name": "Editor",
                "bounds": {"x": 0, "y": 0, "width": 100, "height": 100},
                "children": [{
                    "role": "Button",
                    "name": "Save",
                    "value": "Ready",
                    "bounds": {"x": 10, "y": 20, "width": 20, "height": 10},
                }],
            },
        },
    }

    table = serialize_element_table(
        snapshot,
        window_rect=(100, 50, 200, 150),
        screen_size=(500, 300),
    )

    assert table == [
        {
            "id": "1",
            "role": "window",
            "name": "Editor",
            "value": "",
            "rect": {"x": 100, "y": 50, "w": 200, "h": 150},
        },
        {
            "id": "2",
            "role": "Button",
            "name": "Save",
            "value": "Ready",
            "rect": {"x": 120, "y": 80, "w": 40, "h": 15},
        },
    ]


def test_normalize_uia_rect_maps_dpi_space_and_clamps_to_screenshot():
    rect = normalize_uia_rect(
        {"left": 30, "top": 30, "right": 80, "bottom": 80},
        source_window=(0, 0, 100, 100),
        target_window=(100, 50, 200, 200),
        screen_size=(250, 200),
    )

    assert rect == {"x": 160, "y": 110, "w": 90, "h": 90}
