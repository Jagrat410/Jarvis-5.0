"""Strict, non-executing parser for bounded computer-control command lines."""

from __future__ import annotations

import platform
import re
from dataclasses import dataclass
from typing import Any

MAX_LINE_LENGTH = 2_000
MAX_LINES = 50
MAX_WAIT_MS = 10_000
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
_KEY_ALIASES = {
    "control": "ctrl",
    "ctl": "ctrl",
    "command": "cmd",
    "meta": "cmd",
    "super": "cmd",
    "option": "alt",
    "escape": "esc",
    "return": "enter",
}
_NAMED_KEYS = {
    "enter", "esc", "tab", "space", "backspace", "delete", "home", "end",
    "pageup", "pagedown", "left", "right", "up", "down", "insert",
    "printscreen", "pause", "capslock", "numlock", "scrolllock",
}
_MODIFIERS = {"ctrl", "alt", "shift", "cmd", "win"}
_ALLOWED_VERBS = {
    "move",
    "hover",
    "click",
    "rightclick",
    "double",
    "doubleclick",
    "drag",
    "scroll",
    "type",
    "press",
    "hotkey",
    "wait",
}


class LineParseError(ValueError):
    """A command line is malformed, unsafe, or outside the screen bounds."""


@dataclass(frozen=True)
class ParsedLine:
    verb: str
    parameters: dict[str, Any]
    normalized_line: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "verb": self.verb,
            "parameters": self.parameters,
            "normalized_line": self.normalized_line,
        }


def _number(token: str) -> int:
    if not _NUMBER.fullmatch(token):
        raise LineParseError(f"Expected a numeric coordinate, received {token!r}.")
    value = float(token)
    if not -2**31 <= value < 2**31:
        raise LineParseError("Coordinate is outside the supported numeric range.")
    return round(value)


def _key(token: str, *, is_windows: bool) -> str:
    value = _KEY_ALIASES.get(token.casefold(), token.casefold())
    if value == "cmd" and is_windows:
        value = "win"
    if value in _MODIFIERS:
        return value
    if re.fullmatch(r"[a-z0-9]", value):
        return value
    if re.fullmatch(r"f(?:[1-9]|1[0-9]|2[0-4])", value):
        return value
    if value in _NAMED_KEYS or value in {"-", "=", "[", "]", "\\", ";", "'", ",", ".", "/", "`"}:
        return value
    raise LineParseError(f"Unsupported key {token!r}.")


def _quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


class LineParser:
    """Parse command lines against explicit screen dimensions; never execute."""

    def __init__(
        self,
        width: int,
        height: int,
        *,
        platform_name: str | None = None,
    ) -> None:
        if (
            not isinstance(width, int) or isinstance(width, bool) or width <= 0
            or not isinstance(height, int) or isinstance(height, bool) or height <= 0
        ):
            raise ValueError("width and height must be positive integers.")
        self.width = width
        self.height = height
        self.is_windows = (platform_name or platform.system()).casefold() in {
            "windows", "win32", "nt",
        }

    def parse_line(self, line: str) -> ParsedLine | None:
        if not isinstance(line, str):
            raise TypeError("command line must be a string.")
        if len(line) > MAX_LINE_LENGTH:
            raise LineParseError(f"Command line exceeds {MAX_LINE_LENGTH} characters.")
        text = line.strip()
        if not text or text.startswith(("#", "//")):
            return None
        match = re.match(r"^([A-Za-z_]+)\b(.*)$", text)
        if match is None:
            raise LineParseError("Command line must start with an allowed verb.")
        raw_verb = match.group(1).casefold()
        if raw_verb not in _ALLOWED_VERBS:
            raise LineParseError(f"Unsupported command verb {raw_verb!r}.")
        rest = match.group(2).strip()
        verb = {
            "hover": "move",
            "rightclick": "click",
            "doubleclick": "double",
            "hotkey": "press",
        }.get(raw_verb, raw_verb)
        if verb == "type":
            value = rest[1:-1] if (
                len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in {"'", '"'}
            ) else rest
            if not value or len(value) > MAX_LINE_LENGTH or not value.isprintable():
                raise LineParseError("type requires non-empty printable text.")
            return ParsedLine("type", {"text": value}, f"type {_quote(value)}")
        if verb == "wait":
            token = rest.removesuffix("ms").strip()
            milliseconds = _number(token)
            if not 0 <= milliseconds <= MAX_WAIT_MS:
                raise LineParseError(f"wait must be between 0 and {MAX_WAIT_MS} milliseconds.")
            return ParsedLine("wait", {"milliseconds": milliseconds}, f"wait {milliseconds}")
        if verb in {"press"}:
            chord = rest.strip()
            if chord.startswith(":"):
                chord = chord[1:].strip()
            parts = [part for part in re.split(r"[+\s]+", chord) if part]
            if not parts or len(parts) > 5:
                raise LineParseError("press requires a key or chord of at most five keys.")
            keys = [_key(part, is_windows=self.is_windows) for part in parts]
            if len(set(keys)) != len(keys):
                raise LineParseError("A key chord cannot repeat the same key.")
            modifiers = [key for key in keys if key in _MODIFIERS]
            non_modifiers = [key for key in keys if key not in _MODIFIERS]
            if len(non_modifiers) > 1:
                raise LineParseError("A key chord may contain at most one non-modifier key.")
            ordered = [*modifiers, *non_modifiers]
            return ParsedLine("press", {"keys": ordered}, "press " + "+".join(ordered))

        tokens = [token for token in re.split(r"[\s,]+", rest) if token]
        coordinate_count = {
            "move": 2,
            "click": 2,
            "double": 2,
            "drag": 4,
            "scroll": 4,
        }[verb]
        if len(tokens) < coordinate_count:
            raise LineParseError(f"{verb} requires {coordinate_count} coordinates.")
        coords = [_number(token) for token in tokens[:coordinate_count]]
        pairs = [(coords[i], coords[i + 1]) for i in range(0, coordinate_count, 2)]
        for x, y in pairs:
            if not (0 <= x < self.width and 0 <= y < self.height):
                raise LineParseError(
                    f"point ({x}, {y}) is outside screen bounds {self.width}x{self.height}."
                )
        if verb == "move":
            params = {"x": coords[0], "y": coords[1]}
        elif verb == "double":
            params = {"x": coords[0], "y": coords[1], "clicks": 2}
        elif verb == "drag":
            params = {
                "x1": coords[0], "y1": coords[1],
                "x2": coords[2], "y2": coords[3],
            }
        elif verb == "scroll":
            params = {
                "x": coords[0], "y": coords[1],
                "dx": coords[2], "dy": coords[3],
            }
        else:
            params = {"x": coords[0], "y": coords[1], "button": "left", "clicks": 1}
            for option in tokens[2:]:
                lowered = option.casefold()
                if lowered in {"left", "right", "middle"}:
                    params["button"] = lowered
                elif re.fullmatch(r"x[1-3]", lowered):
                    params["clicks"] = int(lowered[1])
                else:
                    raise LineParseError(f"Unsupported click option {option!r}.")
        normalized = verb + " " + " ".join(str(value) for value in coords)
        if verb == "click":
            normalized += f" {params['button']} x{params['clicks']}"
        return ParsedLine(verb, params, normalized)

    def parse(self, text: str) -> list[ParsedLine]:
        if not isinstance(text, str):
            raise TypeError("command text must be a string.")
        lines = text.splitlines()
        if len(lines) > MAX_LINES:
            raise LineParseError(f"At most {MAX_LINES} command lines are allowed.")
        commands = []
        for line in lines:
            parsed = self.parse_line(line)
            if parsed is not None:
                commands.append(parsed)
        return commands
