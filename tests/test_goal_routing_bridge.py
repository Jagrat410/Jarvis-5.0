from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import main
from engines.autonomous_bridge import AutonomousBridge


@pytest.fixture(autouse=True)
def prevent_writing_user_session_state(monkeypatch):
    monkeypatch.setattr(main, "save_session_checkpoint", lambda *_args: None)


def make_jarvis_live(*, bridge=None):
    """Build only the routing state, without starting Qt, audio, or Gemini."""
    jarvis = main.JarvisLive.__new__(main.JarvisLive)
    jarvis._loop = object()
    jarvis.session = SimpleNamespace(send_client_content=Mock(return_value=object()))
    jarvis._wake_enabled = False
    jarvis._awake = True
    jarvis.ui = SimpleNamespace(write_log=Mock())
    jarvis._autonomous_bridge = bridge or SimpleNamespace(
        submit=Mock(return_value=True),
        awaiting_response=False,
    )
    return jarvis


@pytest.mark.parametrize(
    ("text", "expected_goal"),
    [
        ("@goal Find options, then compare them", "Find options, then compare them"),
        ("@goal Find options and next compare the prices", "Find options and next compare the prices"),
    ],
)
def test_explicit_multistep_goal_is_submitted_to_reasoning_bridge(
    monkeypatch, text, expected_goal
):
    live_send = Mock(side_effect=lambda coroutine, _loop: asyncio.run(coroutine))
    monkeypatch.setattr(main.asyncio, "run_coroutine_threadsafe", live_send)
    jarvis = make_jarvis_live()

    jarvis._on_text_command(text)

    jarvis._autonomous_bridge.submit.assert_called_once_with(expected_goal)
    live_send.assert_not_called()
    jarvis.session.send_client_content.assert_not_called()


@pytest.mark.parametrize(
    "text",
    [
        "Hello, Jarvis!",
        "What time is it?",
        "Open the calculator",
        "Tell me what comes next in the story",
    ],
)
def test_conversation_and_simple_commands_use_fast_live_route(monkeypatch, text):
    live_send = Mock(side_effect=lambda coroutine, _loop: asyncio.run(coroutine))
    monkeypatch.setattr(main.asyncio, "run_coroutine_threadsafe", live_send)
    jarvis = make_jarvis_live()

    jarvis._on_text_command(text)

    jarvis._autonomous_bridge.submit.assert_not_called()
    jarvis.session.send_client_content.assert_called_once_with(
        turns={"role": "user", "parts": [{"text": text}]},
        turn_complete=True,
    )
    live_send.assert_called_once()
    assert live_send.call_args.args[1] is jarvis._loop


def test_single_step_goal_marker_falls_back_to_live_route(monkeypatch):
    live_send = Mock(side_effect=lambda coroutine, _loop: asyncio.run(coroutine))
    monkeypatch.setattr(main.asyncio, "run_coroutine_threadsafe", live_send)
    jarvis = make_jarvis_live()

    jarvis._on_text_command("@goal Open the calculator")

    jarvis._autonomous_bridge.submit.assert_not_called()
    jarvis.session.send_client_content.assert_called_once_with(
        turns={"role": "user", "parts": [{"text": "Open the calculator"}]},
        turn_complete=True,
    )
    live_send.assert_called_once()


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (RuntimeError("MVP runtime unavailable"), "MVP runtime unavailable"),
        (RuntimeError("tool execution failed"), "tool execution failed"),
    ],
)
def test_brain_errors_are_logged_and_reported_without_escaping(
    caplog, failure, message
):
    updates = []
    bridge = AutonomousBridge(on_update=updates.append)
    bridge._active = True
    bridge._ensure_worker = Mock(side_effect=failure)
    bridge._send = Mock()

    bridge._run_goal("Find options, then compare them", was_awaiting_response=False)

    assert bridge._active is False
    assert any(message in update for update in updates)
    assert "Autonomous goal failed" in caplog.text
