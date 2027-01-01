"""Local, offline post-action checks for processes and accessible UI trees."""

from __future__ import annotations

import importlib
import os
import time
from typing import Any, Callable
from urllib.parse import urlparse

from core.accessibility_bridge import (
    AccessibilityBridgeError,
    accessibility_snapshot,
)
from core.lazyimport import installed
from core.visual_assertion import verify_screen_state


class ActionVerifier:
    """Verify process state and UI presence without exposing captured UI text."""

    def __init__(
        self,
        *,
        snapshotter: Callable[..., dict[str, Any]] | None = None,
        process_module: Any = None,
    ) -> None:
        self._snapshotter = snapshotter or accessibility_snapshot
        self._process_module = process_module

    def _psutil(self):
        if self._process_module is not None:
            return self._process_module
        if not installed("psutil"):
            return None
        try:
            self._process_module = importlib.import_module("psutil")
        except (ImportError, OSError):
            return None
        return self._process_module

    def process_terminated(self, pid: int) -> dict[str, Any]:
        """Report terminated only when psutil can confirm the PID is gone."""
        psutil = self._psutil()
        if psutil is None:
            return {
                "verified": False,
                "status": "unavailable",
                "reason": "psutil is unavailable",
            }
        try:
            process = psutil.Process(pid)
            running = process.is_running()
            status = process.status() if running else None
            terminated = not running or status == psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            terminated = True
        except (psutil.AccessDenied, OSError) as exc:
            return {
                "verified": False,
                "status": "unknown",
                "reason": type(exc).__name__,
            }
        except Exception as exc:
            return {
                "verified": False,
                "status": "unknown",
                "reason": type(exc).__name__,
            }
        return {
            "verified": terminated,
            "status": "terminated" if terminated else "running",
        }

    @staticmethod
    def _tree(snapshot: dict[str, Any]) -> Any:
        data = snapshot.get("data")
        if not isinstance(data, dict):
            return None
        return data.get("tree", data.get("elements"))

    @staticmethod
    def _walk(tree: Any):
        if isinstance(tree, dict):
            yield tree
            for value in tree.values():
                if isinstance(value, (dict, list)):
                    yield from ActionVerifier._walk(value)
        elif isinstance(tree, list):
            for value in tree:
                yield from ActionVerifier._walk(value)

    @staticmethod
    def _node_text(node: dict[str, Any]) -> str:
        values = []
        for key in ("name", "title", "text", "value", "label", "description"):
            value = node.get(key)
            if isinstance(value, str):
                values.append(value)
        return " ".join(values).casefold()

    @staticmethod
    def _target_token(target: str) -> str:
        parsed = urlparse(target if "://" in target else f"https://{target}")
        host = (parsed.hostname or target).strip().casefold()
        path = parsed.path.strip("/").casefold()
        return " ".join(part for part in (host, path) if part)

    @staticmethod
    def _contains(text: str, target: str) -> bool:
        normalized = " ".join(str(text or "").casefold().split())
        tokens = [
            token for token in ActionVerifier._target_token(target).split()
            if token and token not in {"www"}
        ]
        return bool(tokens) and all(token in normalized for token in tokens)

    @staticmethod
    def _shell_target_present(app_name: str) -> bool:
        """Check stable Windows shell windows without requiring a UIA tree."""
        if os.name != "nt":
            return False
        target = app_name.casefold()
        if not any(word in target for word in ("desktop", "taskbar", "start")):
            return False
        try:
            import ctypes

            user32 = ctypes.windll.user32
            if "taskbar" in target or "start" in target:
                return bool(user32.FindWindowW("Shell_TrayWnd", None))
            return bool(
                user32.FindWindowW("Progman", None)
                or user32.FindWindowW("WorkerW", None)
            )
        except Exception:
            return False

    def _simple_evidence(
        self,
        app_name: str,
        *,
        target_text: str | None,
        matches: list[Any],
    ) -> dict[str, Any] | None:
        """Prefer foreground/window/process evidence before querying UIA."""
        try:
            from core.visual_assertion import _active_window_title

            foreground_title = _active_window_title()
        except Exception:
            foreground_title = ""

        if target_text and self._contains(foreground_title, target_text):
            return {
                "verified": True,
                "status": "verified",
                "foreground_window": True,
                "target_found": True,
                "verification": "foreground_title",
            }
        if not target_text and self._contains(foreground_title, app_name):
            return {
                "verified": True,
                "status": "verified",
                "foreground_window": True,
                "window_present": True,
                "verification": "foreground_title",
            }

        if not target_text and self._shell_target_present(app_name):
            return {
                "verified": True,
                "status": "verified",
                "window_present": True,
                "verification": "windows_shell_window",
            }

        if matches:
            matching_window = next(
                (match for match in matches if getattr(match, "titles", None)),
                None,
            )
            if not target_text:
                evidence = matching_window or matches[0]
                return {
                    "verified": True,
                    "status": "verified",
                    "window_present": bool(matching_window),
                    "process_match": True,
                    "application": getattr(evidence, "name", app_name),
                    "verification": (
                        "visible_window_process"
                        if matching_window
                        else "process_match"
                    ),
                }

        return None
    def verify_ui(
        self,
        app_name: str,
        *,
        target_text: str | None = None,
        timeout: float = 0.0,
        poll_interval: float = 0.25,
    ) -> dict[str, Any]:
        """Verify app/target presence using fast window signals before UIA.

        Snapshot contents are intentionally not returned or logged; only a
        bounded status and snapshot identifier are exposed to the caller.
        """
        deadline = time.monotonic() + max(timeout, 0.0)
        last_status = "unavailable"
        last_reason = "agent-desktop snapshot is unavailable"
        snapshot_id = None
        from core.appidentity import running
        try:
            matches = running(app_name)
        except Exception:
            matches = []
        cli_app_name = matches[0].name if matches else app_name

        simple = self._simple_evidence(
            app_name,
            target_text=target_text,
            matches=matches,
        )
        if simple is not None:
            return simple

        if target_text:
            try:
                if verify_screen_state(
                    target_text,
                    [target_text],
                    timeout_sec=min(int(max(timeout, 0.0)), 1),
                ):
                    return {
                        "verified": True,
                        "status": "verified",
                        "target_found": True,
                        "verification": "screen_presence",
                    }
            except Exception:
                pass
        else:
            try:
                if verify_screen_state(
                    app_name,
                    [app_name],
                    timeout_sec=min(int(max(timeout, 0.0)), 1),
                ):
                    return {
                        "verified": True,
                        "status": "verified",
                        "window_present": True,
                        "verification": "screen_presence",
                    }
            except Exception:
                pass

        while True:
            try:
                remaining = max(deadline - time.monotonic(), 0.1)
                if self._snapshotter is accessibility_snapshot and timeout > 0:
                    snapshot = self._snapshotter(
                        cli_app_name,
                        timeout=min(remaining, 1.5),
                    )
                else:
                    snapshot = self._snapshotter(cli_app_name)
            except (AccessibilityBridgeError, OSError, ValueError) as exc:
                last_status = "unavailable"
                last_reason = type(exc).__name__
            except Exception as exc:
                last_status = "error"
                last_reason = type(exc).__name__
            else:
                if not isinstance(snapshot, dict) or snapshot.get("ok") is not True:
                    error = snapshot.get("error") if isinstance(snapshot, dict) else None
                    last_status = "unavailable"
                    last_reason = (
                        str(error.get("code") or "snapshot failed")
                        if isinstance(error, dict)
                        else "snapshot failed"
                    )
                else:
                    data = snapshot.get("data")
                    snapshot_id = (
                        data.get("snapshot_id")
                        if isinstance(data, dict)
                        else None
                    )
                    tree = self._tree(snapshot)
                    nodes = list(self._walk(tree))
                    if not isinstance(snapshot_id, str) or not snapshot_id:
                        last_status = "unverified"
                        last_reason = "snapshot identity is missing"
                    elif not nodes:
                        last_status = "unverified"
                        last_reason = "accessibility tree is empty"
                    elif target_text:
                        tokens = self._target_token(target_text).split()
                        found = any(
                            all(token in self._node_text(node) for token in tokens)
                            for node in nodes
                        )
                        if found:
                            return {
                                "verified": True,
                                "status": "verified",
                                "snapshot_id": snapshot_id,
                                "target_found": True,
                                "verification": "accessibility_target",
                            }
                        last_status = "unverified"
                        last_reason = "target was not present in the accessibility tree"
                    else:
                        last_status = "unverified"
                        last_reason = "window was not present in the accessibility tree"

            if time.monotonic() >= deadline:
                break
            remaining = max(deadline - time.monotonic(), 0.01)
            time.sleep(min(max(poll_interval, 0.01), remaining))

        result = {
            "verified": False,
            "status": last_status,
            "reason": last_reason,
        }
        if snapshot_id:
            result["snapshot_id"] = snapshot_id
        if target_text:
            result["target_found"] = False
        else:
            result["window_present"] = False
        return result
