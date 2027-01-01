from pathlib import Path

import pytest

from core.action_loader import discover_actions
from core.command_parser import LineParseError, LineParser

ROOT = Path(__file__).resolve().parents[1]


def test_computer_control_is_exposed_as_a_live_action():
    registry = discover_actions(
        ROOT / "actions",
        logger=lambda _message: None,
    )

    declaration = next(
        item
        for item in registry.get_tool_declarations()
        if item["name"] == "computer_control"
    )
    assert "interact with this computer's screen" in declaration["description"]
    actions = declaration["parameters"]["properties"]["action"]["description"]
    assert "uia_snapshot" in actions
    assert "uia_click" in actions
    assert "uia_type" in actions
    assert "screen_click" in actions
    assert "click_element" in actions
    assert "parse_commands" in actions


def test_system_prompt_routes_explicit_screen_interaction_to_computer_control():
    prompt = (ROOT / "core" / "prompt.txt").read_text(encoding="utf-8")

    assert "[ON-SCREEN COMPUTER CONTROL]" in prompt
    assert "use the listed computer_control tool" in prompt
    assert "fresh snapshot-qualified ref" in prompt
    assert "never click guessed coordinates" in prompt
    assert "HUD confirmation before acting" in prompt
    assert "If a tool or policy requires confirmation, ask the user and wait" in prompt
    assert "Never bypass ActionGateway, SecurityGuard" in prompt


def test_line_parser_normalizes_modifiers_and_bounds_wait_time():
    parser = LineParser(1920, 1080, platform_name="windows")

    parsed = parser.parse_line("hotkey command+shift+s")
    wait = parser.parse_line("wait 10000")

    assert parsed is not None
    assert parsed.parameters["keys"] == ["win", "shift", "s"]
    assert wait is not None
    assert wait.parameters["milliseconds"] == 10_000
    with pytest.raises(LineParseError, match="wait"):
        parser.parse_line("wait 10001")


@pytest.mark.parametrize(
    "command",
    ["launch calculator", "click 1920 0", "move 0 -1", "drag 10 10 2000 20"],
)
def test_line_parser_rejects_unknown_verbs_and_out_of_bounds_points(command):
    parser = LineParser(1920, 1080)

    with pytest.raises(LineParseError):
        parser.parse_line(command)
