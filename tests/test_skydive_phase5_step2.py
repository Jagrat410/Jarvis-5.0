import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import actions.computer_control as computer_control
import core.visual_loop as visual_loop
import main
from core.mcp_manager import MCPManager
from core.visual_loop import EphemeralFrameBuffer, ExcludedWindowCapture, PerAppMemoryStore


def test_per_app_memory_matches_scrubbed_active_key_and_persists_no_secrets(tmp_path):
    path = tmp_path / "per-app-memory.json"
    store = PerAppMemoryStore(path, max_apps=2, max_items_per_category=2)
    store.activate(
        "notepad.exe",
        "Editor C:\\Users\\Alice\\draft.txt api_key=first-secret",
    )
    store.remember("shortcuts", "Use Ctrl+Shift+S; session_token=secret-value")
    store.remember("quirks", "Bearer abc.def-secret")
    store.flush()

    reloaded = PerAppMemoryStore(path)
    notes = reloaded.activate(
        "notepad.exe",
        "Editor C:\\Users\\Bob\\other.txt api_key=second-secret",
    )
    assert notes["shortcuts"] == [
        "Use Ctrl+Shift+S; session_token=[REDACTED]"
    ]
    assert notes["quirks"] == ["Bearer [REDACTED]"]
    assert reloaded.activate("calculator.exe", "Calculator")["shortcuts"] == []

    persisted = path.read_text(encoding="utf-8")
    for secret in (
        "first-secret", "second-secret", "secret-value", "abc.def-secret",
        "Alice", "Bob", "draft.txt", "other.txt",
    ):
        assert secret not in persisted
    assert json.loads(persisted)["version"] == 1


def test_private_and_excluded_apps_block_capture_and_ring_is_bounded(
    monkeypatch, tmp_path, request,
):
    request.addfinalizer(lambda: visual_loop.configure_capture_privacy([]))
    visual_loop.configure_capture_privacy(["PrivateApp"])
    record = SimpleNamespace(title="PrivateApp - Account", process_name="privateapp.exe")
    monkeypatch.setattr(visual_loop, "_WINDOW_ORACLE", SimpleNamespace(
        foreground_window=lambda: record,
    ))
    monkeypatch.setattr(
        visual_loop, "_capture_image",
        lambda: pytest.fail("privacy-blocked capture touched the screen"),
    )
    with pytest.raises(ExcludedWindowCapture):
        visual_loop._capture_snapshot(tmp_path / "blocked.jpg")
    assert not (tmp_path / "blocked.jpg").exists()

    monkeypatch.setenv("JARVIS_PRIVATE_MODE", "1")
    with pytest.raises(ExcludedWindowCapture):
        visual_loop._capture_snapshot(tmp_path / "private.jpg")

    ring = EphemeralFrameBuffer(max_items=2)
    ring.append(b"one")
    ring.append(b"two")
    ring.append(b"three")
    assert ring.snapshot() == (b"two", b"three")
    visual_loop.clear_privacy_buffers()
    assert ring.snapshot() == ()
    assert visual_loop.active_per_app_memory() == {}


def test_screen_find_uses_accessibility_before_coordinate_vision(monkeypatch):
    monkeypatch.setattr(
        computer_control, "foreground_window_exclusion_reason", lambda: None,
    )
    monkeypatch.setattr(
        computer_control,
        "_current_element_table",
        lambda _params: (
            "notepad",
            {},
            [{
                "name": "Save document",
                "role": "button",
                "rect": {"x": 40, "y": 60, "w": 20, "h": 10},
            }],
        ),
    )
    monkeypatch.setattr(
        computer_control, "_clamp_to_primary_screen",
        lambda x, y: (x, y),
    )
    monkeypatch.setattr(
        computer_control, "_get_api_key",
        lambda: pytest.fail("vision fallback ran before accessible lookup"),
    )
    assert computer_control._screen_find("save document") == (50, 65)


def test_unclassified_mcp_tools_wait_for_hud_confirmation(monkeypatch):
    calls = []
    request = {}

    class Manager:
        def call_tool(self, name, arguments):
            calls.append((name, arguments))
            return {"changed": True}

    def confirm(**kwargs):
        request.update(kwargs)
        return "[CONFIRMATION_PENDING]"

    monkeypatch.setattr(main.confirm_gate, "request", confirm)
    target = SimpleNamespace(_mcp_manager=Manager())
    result = main.JarvisLive._request_mcp_tool_confirmation(
        target,
        "mcp_files_write",
        {"confirmed": True, "session_token": "secret-value"},
    )
    assert result == "[CONFIRMATION_PENDING]"
    assert calls == []
    assert "secret-value" not in request["detail"]
    assert request["run"]() == "{'changed': True}"
    assert calls == [(
        "mcp_files_write",
        {"confirmed": True, "session_token": "secret-value"},
    )]


def test_speculative_observation_seams_are_explicitly_dormant_by_default(
    monkeypatch,
):
    monkeypatch.delenv("JARVIS_ENABLE_SPECULATIVE_OBSERVATION", raising=False)
    with pytest.raises(RuntimeError, match="disabled by default"):
        computer_control.read_only_observation("uia_snapshot", {})

    live = object.__new__(main.JarvisLive)
    assert live.start_speculative_call("summarize current app") is None
    with computer_control.speculative_context():
        with pytest.raises(RuntimeError, match="cannot perform click"):
            computer_control._before_os_input("click")

    monkeypatch.setenv("JARVIS_ENABLE_SPECULATIVE_OBSERVATION", "1")
    monkeypatch.setattr(
        computer_control,
        "foreground_window_exclusion_reason",
        lambda: "private mode is enabled",
    )
    with pytest.raises(ExcludedWindowCapture, match="private mode"):
        computer_control.read_only_observation("uia_snapshot", {})


def test_mcp_sdk_requirement_mismatch_is_documented():
    requirements = Path("requirements.txt").read_text(encoding="utf-8")
    assert "mcp>=1.10,<2" in requirements
    assert "does not host FastMCP" in MCPManager.__doc__
