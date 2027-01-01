from types import SimpleNamespace

import pytest

from actions import computer_control
from core.instant_reflex import (
    ReflexIntent,
    match_instant_intent,
    plan_instant_commands,
)


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("click", ReflexIntent("click")),
        ("LEFT CLICK", ReflexIntent("click")),
        ("click here", ReflexIntent("click")),
        ("scroll down", ReflexIntent("scroll", direction="down", amount=3)),
        ("scroll up a bit", ReflexIntent("scroll", direction="up", amount=1)),
        ("scroll left page", ReflexIntent("scroll", direction="left", amount="page")),
        ("scroll right", ReflexIntent("scroll", direction="right", amount=3)),
        ("next tab", ReflexIntent("shortcut", shortcut=("ctrl", "tab"))),
        ("previous tab", ReflexIntent("shortcut", shortcut=("ctrl", "shift", "tab"))),
        ("prev tab", ReflexIntent("shortcut", shortcut=("ctrl", "shift", "tab"))),
        ("new tab", ReflexIntent("shortcut", shortcut=("ctrl", "t"))),
        ("close tab", ReflexIntent("shortcut", shortcut=("ctrl", "w"))),
    ],
)
def test_matcher_accepts_only_supported_exact_intents(text, intent):
    assert match_instant_intent(text, now=100.0) == intent


@pytest.mark.parametrize(
    "text",
    [
        "click the Save button",
        "click the button",
        "scroll down until it loads",
        "find the search box",
        "open calculator",
        "click here and then scroll down",
        "scroll down; click here",
        "please click the menu",
        "click here\nthen scroll",
    ],
)
def test_semantic_and_compound_requests_do_not_match(text):
    assert match_instant_intent(text, now=100.0) is None


@pytest.mark.parametrize("text", ["a little more", "more", "keep scrolling"])
def test_continuation_scroll_requires_recent_scroll(text):
    assert match_instant_intent(text, now=111.0) is None
    assert match_instant_intent(
        text,
        last_scroll=(100.0, 0, 4),
        now=110.0,
    ) is not None
    assert match_instant_intent(
        text,
        last_scroll=(100.0, 0, 4),
        now=110.01,
    ) is None


def test_continuation_uses_recent_scroll_direction_and_half_amount():
    intent = match_instant_intent(
        "a little more",
        last_scroll=(20.0, -6, 0),
        now=25.0,
    )

    assert intent == ReflexIntent("scroll", direction="left", amount=3)


def test_planner_emits_windows_shortcuts_and_bounded_scroll_parameters():
    commands = plan_instant_commands(
        ReflexIntent("shortcut", shortcut=("ctrl", "shift", "tab")),
        width=1920,
        height=1080,
    )
    scroll = plan_instant_commands(
        ReflexIntent("scroll", direction="down", amount="page"),
        width=1920,
        height=1080,
    )

    assert commands == [{
        "verb": "hotkey",
        "parameters": {"keys": ["ctrl", "shift", "tab"]},
    }]
    assert scroll == [{
        "verb": "scroll",
        "parameters": {"direction": "down", "amount": 8},
    }]


def test_planner_requires_a_valid_pointer_for_click():
    intent = ReflexIntent("click")

    assert plan_instant_commands(intent, width=100, height=80) == []
    assert plan_instant_commands(
        intent,
        width=100,
        height=80,
        cursor=(24, 31),
    ) == [{
        "verb": "click",
        "parameters": {"x": 24, "y": 31},
    }]


def test_screen_click_runs_local_reflex_before_vision_fallback(monkeypatch):
    clicks = []
    vision_calls = []
    monkeypatch.setattr(
        computer_control,
        "pyautogui",
        SimpleNamespace(
            size=lambda: (800, 600),
            position=lambda: (123, 234),
        ),
    )
    monkeypatch.setattr(
        computer_control,
        "_click",
        lambda x, y, *args, **kwargs: clicks.append((x, y)) or "clicked",
    )
    monkeypatch.setattr(
        computer_control,
        "_run_visual_action",
        lambda _action, operation, **_kwargs: operation(),
    )
    monkeypatch.setattr(
        computer_control,
        "_screen_find",
        lambda text: vision_calls.append(text),
    )

    result = computer_control.computer_control(
        {"action": "screen_click", "description": "click here"}
    )

    assert result == "clicked"
    assert clicks == [(123, 234)]
    assert vision_calls == []


def test_screen_click_keeps_uia_ref_target_on_existing_path(monkeypatch):
    vision_calls = []
    monkeypatch.setattr(
        computer_control,
        "pyautogui",
        SimpleNamespace(size=lambda: (800, 600), position=lambda: (123, 234)),
    )
    monkeypatch.setattr(
        computer_control,
        "_screen_find",
        lambda text: vision_calls.append(text) or None,
    )

    result = computer_control.computer_control(
        {
            "action": "screen_click",
            "description": "click here",
            "ref_id": "fresh-uia-ref",
        }
    )

    assert "Element not found" in result
    assert vision_calls == ["click here"]


def test_scroll_action_records_continuation_state(monkeypatch):
    monkeypatch.setattr(computer_control, "_LAST_SCROLL", None)
    monkeypatch.setattr(
        computer_control,
        "_scroll",
        lambda direction, amount: f"Scrolled {direction} ×{amount}",
    )
    monkeypatch.setattr(
        computer_control,
        "_run_visual_action",
        lambda _action, operation, **_kwargs: operation(),
    )

    result = computer_control.computer_control(
        {"action": "scroll", "direction": "down", "amount": 4}
    )

    assert result == "Scrolled down ×4"
    assert computer_control._LAST_SCROLL is not None
    _, dx, dy = computer_control._LAST_SCROLL
    assert (dx, dy) == (0, 4)

