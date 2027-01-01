"""Narrow JSON interface to the agent-desktop accessibility CLI."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from core.coordinate_space import normalize_uia_rect
from core.privacy import scrub_sensitive_text

_REF_PATTERN = re.compile(r"^@[A-Za-z0-9_-]+:e[1-9][0-9]*$")
_CLI_NAME = "agent-desktop"
_COMMAND_TIMEOUT = 30
_SNAPSHOT_TIMEOUT_SECONDS = 1.5


class AccessibilityBridgeError(RuntimeError):
    """CLI unavailable, malformed output, or command execution failure."""


_RECT_KEYS = {
    "bounds",
    "bounding_rect",
    "bounding_rectangle",
    "boundingrectangle",
    "rect",
    "rectangle",
    "bbox",
}
_NAME_KEYS = ("name", "label", "title", "accessible_name", "automation_id")
_VALUE_KEYS = ("value", "current_value", "text", "help_text")
_ROLE_KEYS = ("role", "control_type", "controltype", "type")
_SENSITIVE_FLAGS = {
    "password",
    "passwordfield",
    "protected",
    "sensitive",
    "secure",
    "ispassword",
    "isprotected",
    "issensitive",
    "issecure",
}
_MAX_ELEMENT_ROWS = 150
_MAX_ELEMENT_TEXT = 200


def _first_text(node: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = node.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(
                (scrub_sensitive_text(value, _MAX_ELEMENT_TEXT) or "").split()
            )
    return ""


def _is_sensitive_control(node: dict[str, Any]) -> bool:
    sources = [node]
    for key in ("properties", "attributes", "metadata"):
        nested = node.get(key)
        if isinstance(nested, dict):
            sources.append(nested)
    for source in sources:
        for key, value in source.items():
            normalized_key = re.sub(r"[^a-z0-9]", "", str(key).casefold())
            if normalized_key not in _SENSITIVE_FLAGS:
                continue
            if value is True or (
                isinstance(value, (str, int))
                and str(value).strip().casefold() in {"1", "true", "yes", "on"}
            ):
                return True

    role = _first_text(node, _ROLE_KEYS).casefold()
    name = _first_text(node, _NAME_KEYS).casefold()
    return any(marker in role or marker in name for marker in ("password", "passcode"))


def _node_rect(node: dict[str, Any]) -> Any:
    for key, value in node.items():
        if key.casefold().replace("-", "_") in _RECT_KEYS:
            return value
    return node


def serialize_element_table(
    snapshot: dict[str, Any],
    *,
    window_rect: tuple[int, int, int, int] | None = None,
    screen_size: tuple[int, int] | None = None,
) -> list[dict[str, Any]]:
    """Serialize a UIA tree as bounded, normalized element rows."""
    data = snapshot.get("data") if isinstance(snapshot, dict) else None
    if not isinstance(data, dict):
        return []
    tree = data.get("tree", data.get("elements"))
    if tree is None:
        return []

    nodes: list[dict[str, Any]] = []

    def collect(node: Any) -> None:
        if isinstance(node, dict):
            if any(key in node for key in _ROLE_KEYS) or any(
                key.casefold().replace("-", "_") in _RECT_KEYS for key in node
            ):
                nodes.append(node)
            for value in node.values():
                if isinstance(value, (dict, list)):
                    collect(value)
        elif isinstance(node, list):
            for item in node:
                collect(item)

    collect(tree)
    if not nodes:
        return []

    root_rect = _node_rect(tree) if isinstance(tree, dict) else None
    target_rect = window_rect
    table: list[dict[str, Any]] = []
    seen: set[int] = set()
    for node in nodes:
        identity = id(node)
        if identity in seen:
            continue
        seen.add(identity)
        role = _first_text(node, _ROLE_KEYS)
        sensitive = _is_sensitive_control(node)
        rect = normalize_uia_rect(
            _node_rect(node),
            source_window=root_rect,
            target_window=target_rect,
            screen_size=screen_size,
        )
        if rect is None:
            continue
        row = {
            "id": str(len(table) + 1),
            "role": role or "element",
            "name": _first_text(node, _NAME_KEYS),
            "value": (
                "[REDACTED]"
                if sensitive
                else _first_text(node, _VALUE_KEYS)
            ),
            "rect": rect,
        }
        table.append(row)
        if len(table) >= _MAX_ELEMENT_ROWS:
            break
    return table


class AccessibilityBridge:
    """Fetch UIA snapshots and perform actions on snapshot-qualified refs."""

    def __init__(self, executable: str | None = None) -> None:
        self.executable = executable

    def _executable(self) -> str:
        executable = self.executable or shutil.which(_CLI_NAME)
        if not executable:
            raise AccessibilityBridgeError(
                "agent-desktop CLI is not installed or is not on PATH."
            )
        return executable

    @staticmethod
    def _command(executable: str, arguments: list[str]) -> list[str]:
        path = Path(executable)
        if os.name == "nt" and path.suffix.casefold() in {".cmd", ".bat"}:
            # npm installs its Windows CLI shim as a cmd file. Pass every
            # argument through Windows command-line quoting, without a shell.
            command = subprocess.list2cmdline([executable, *arguments])
            return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", command]
        return [executable, *arguments]

    def _run(
        self,
        arguments: list[str],
        *,
        stdin: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        executable = self._executable()
        try:
            completed = subprocess.run(
                self._command(executable, arguments),
                input=stdin,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_COMMAND_TIMEOUT if timeout is None else max(float(timeout), 0.1),
                shell=False,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AccessibilityBridgeError(
                f"agent-desktop {arguments[0]} failed: {type(exc).__name__}"
            ) from exc

        try:
            envelope = json.loads(completed.stdout)
        except (TypeError, json.JSONDecodeError) as exc:
            detail = (completed.stderr or completed.stdout or "").strip()
            raise AccessibilityBridgeError(
                "agent-desktop returned invalid JSON"
                + (f": {detail[:300]}" if detail else ".")
            ) from exc

        if not isinstance(envelope, dict) or not isinstance(envelope.get("ok"), bool):
            raise AccessibilityBridgeError(
                "agent-desktop returned an invalid response envelope."
            )
        if completed.returncode != 0 and envelope["ok"]:
            raise AccessibilityBridgeError(
                f"agent-desktop exited with status {completed.returncode}."
            )
        return envelope

    @staticmethod
    def _app_arguments(app_name: str, window_id: str | None = None) -> list[str]:
        if not isinstance(app_name, str) or not app_name.strip():
            raise ValueError("app_name must be a non-empty string.")
        # agent-desktop emits its JSON envelope by default; newer Windows
        # builds reject the old, undocumented --format option.
        arguments = ["--app", app_name.strip(), "-i"]
        if window_id is not None:
            if not isinstance(window_id, str) or not window_id.strip():
                raise ValueError("window_id must be a non-empty string when provided.")
            arguments.extend(["--window-id", window_id.strip()])
        return arguments

    def snapshot(
        self,
        app_name: str,
        *,
        window_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Return a bounded tree snapshot or a degraded fallback envelope."""
        try:
            result = self._run(
                ["snapshot", *self._app_arguments(app_name, window_id)],
                timeout=_SNAPSHOT_TIMEOUT_SECONDS if timeout is None else min(
                    max(float(timeout), 0.1),
                    _SNAPSHOT_TIMEOUT_SECONDS,
                ),
            )
        except (AccessibilityBridgeError, OSError, ValueError) as exc:
            reason = str(exc)
            code = (
                "UIA_TIMEOUT"
                if "TimeoutExpired" in reason or "timed out" in reason.casefold()
                else "UIA_UNAVAILABLE"
            )
            return {
                "version": "fallback",
                "ok": False,
                "command": "snapshot",
                "status": "degraded",
                "data": {
                    "snapshot_id": None,
                    "tree": None,
                    "complete": False,
                    "fallback": {
                        "usable": True,
                        "checks": [
                            "foreground_window",
                            "visible_window",
                            "process",
                            "screen",
                        ],
                    },
                },
                "error": {
                    "code": code,
                    "message": reason,
                },
            }
        if not result["ok"]:
            error = result.get("error")
            result.setdefault("status", "degraded")
            data = result.get("data")
            if not isinstance(data, dict):
                data = {}
                result["data"] = data
            data.setdefault("snapshot_id", None)
            data.setdefault("tree", None)
            data.setdefault("complete", False)
            data.setdefault("fallback", {
                "usable": True,
                "checks": [
                    "foreground_window",
                    "visible_window",
                    "process",
                    "screen",
                ],
            })
            if not isinstance(error, dict):
                result["error"] = {
                    "code": "UIA_UNAVAILABLE",
                    "message": str(error or "UIA snapshot failed"),
                }
        return result

    @staticmethod
    def _error_code(result: dict[str, Any]) -> Any:
        error = result.get("error")
        return error.get("code") if isinstance(error, dict) else None

    @staticmethod
    def _disposition(result: dict[str, Any]) -> dict[str, Any]:
        data = result.get("data")
        disposition = data.get("disposition") if isinstance(data, dict) else None
        if isinstance(disposition, dict):
            return disposition
        return {"delivery": "unknown", "retry": "unknown"}

    @staticmethod
    def _validate_ref(ref: str) -> str:
        if not isinstance(ref, str) or not _REF_PATTERN.fullmatch(ref):
            raise ValueError("ref must be snapshot-qualified, e.g. @s8f3k2p9:e8.")
        return ref

    def click_and_observe(
        self,
        app_name: str,
        ref: str,
        *,
        window_id: str | None = None,
    ) -> dict[str, Any]:
        """Click a qualified ref once, then return a fresh tree for verification.

        Stale or ambiguous targets are never retried. A new snapshot is returned
        so the caller can select the right current ref before a separate action.
        """
        self._app_arguments(app_name, window_id)
        ref = self._validate_ref(ref)
        action = self._run(["click", ref])
        if not action["ok"]:
            if self._error_code(action) in {"STALE_REF", "AMBIGUOUS_TARGET"}:
                try:
                    action["fresh_snapshot"] = self.snapshot(
                        app_name, window_id=window_id,
                    )
                except (AccessibilityBridgeError, ValueError) as exc:
                    action["refresh_error"] = str(exc)
            return action

        try:
            observation = self.snapshot(app_name, window_id=window_id)
        except (AccessibilityBridgeError, ValueError) as exc:
            return {
                "ok": False,
                "command": "click",
                "error": {
                    "code": "POST_ACTION_OBSERVATION_FAILED",
                    "message": str(exc),
                    "disposition": self._disposition(action),
                },
                "action": action.get("data"),
            }
        if observation.get("ok") is not True:
            error = observation.get("error")
            observation_data = observation.get("data")
            return {
                "ok": False,
                "command": "click",
                "error": {
                    "code": "POST_ACTION_OBSERVATION_FAILED",
                    "message": (
                        error.get("message", "UIA snapshot unavailable")
                        if isinstance(error, dict)
                        else "UIA snapshot unavailable"
                    ),
                    "disposition": self._disposition(action),
                },
                "action": action.get("data"),
                "fallback": (
                    observation_data.get("fallback")
                    if isinstance(observation_data, dict)
                    else None
                ),
            }
        return {
            "ok": True,
            "command": "click",
            "action": action.get("data"),
            "verification_snapshot": observation,
        }

    def type_and_observe(
        self,
        app_name: str,
        ref: str,
        text: str,
        *,
        window_id: str | None = None,
    ) -> dict[str, Any]:
        """Type via stdin, then observe the resulting accessibility tree."""
        self._app_arguments(app_name, window_id)
        ref = self._validate_ref(ref)
        if not isinstance(text, str):
            raise TypeError("text must be a string.")
        action = self._run(["type", ref, "--stdin"], stdin=text)
        if not action["ok"]:
            if self._error_code(action) in {"STALE_REF", "AMBIGUOUS_TARGET"}:
                try:
                    action["fresh_snapshot"] = self.snapshot(
                        app_name, window_id=window_id,
                    )
                except (AccessibilityBridgeError, ValueError) as exc:
                    action["refresh_error"] = str(exc)
            return action
        try:
            observation = self.snapshot(app_name, window_id=window_id)
        except (AccessibilityBridgeError, ValueError) as exc:
            return {
                "ok": False,
                "command": "type",
                "error": {
                    "code": "POST_ACTION_OBSERVATION_FAILED",
                    "message": str(exc),
                    "disposition": self._disposition(action),
                },
                "action": action.get("data"),
            }
        if observation.get("ok") is not True:
            error = observation.get("error")
            observation_data = observation.get("data")
            return {
                "ok": False,
                "command": "type",
                "error": {
                    "code": "POST_ACTION_OBSERVATION_FAILED",
                    "message": (
                        error.get("message", "UIA snapshot unavailable")
                        if isinstance(error, dict)
                        else "UIA snapshot unavailable"
                    ),
                    "disposition": self._disposition(action),
                },
                "action": action.get("data"),
                "fallback": (
                    observation_data.get("fallback")
                    if isinstance(observation_data, dict)
                    else None
                ),
            }
        return {
            "ok": True,
            "command": "type",
            "action": action.get("data"),
            "verification_snapshot": observation,
        }


_default_bridge = AccessibilityBridge()


def accessibility_snapshot(
    app_name: str,
    *,
    window_id: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    return _default_bridge.snapshot(
        app_name,
        window_id=window_id,
        timeout=timeout,
    )


def accessibility_click(
    app_name: str,
    ref: str,
    *,
    window_id: str | None = None,
) -> dict[str, Any]:
    return _default_bridge.click_and_observe(
        app_name, ref, window_id=window_id,
    )


def accessibility_type(
    app_name: str,
    ref: str,
    text: str,
    *,
    window_id: str | None = None,
) -> dict[str, Any]:
    return _default_bridge.type_and_observe(
        app_name, ref, text, window_id=window_id,
    )