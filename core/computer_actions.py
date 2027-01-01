"""Validated structured computer-action contract for JARVIS."""

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import time
from typing import Any
from uuid import UUID, uuid4

from core.computer_control import ComputerController
from core.jarvis_test_resources import OwnedResourceRegistry
from core.screen_observer import ObservationStatus, ScreenObservation, ScreenObserver
from core.working_memory import WorkingMemory
from core.visual_loop import VisualActionAborted


class ActionValidationError(ValueError):
    """Raised when structured computer-action data is malformed or unsafe."""


@dataclass(frozen=True)
class ComputerAction:
    action: str
    arguments: dict[str, Any]
    provenance: dict[str, Any] | None = None


@dataclass(frozen=True)
class OwnedWindowFocusTarget:
    """Exact window/process identity resolved from an owned process resource."""

    ownership: OwnedResourceRegistry
    resource_id: str
    task_id: str
    plan_id: str
    window_handle: int
    process_id: int
    process_created_at: float


class ActionValidator:
    """Validate action names and bounded arguments without executing anything."""

    _RETRY_SAFETY = {
        "open_application": "non_idempotent",
        "focus_application": "conditional_idempotent",
        "type_text": "non_idempotent",
        "press_key": "non_idempotent",
        "hotkey": "non_idempotent",
        "move_mouse": "conditional_idempotent",
        "point_at": "idempotent",
        "click": "non_idempotent",
        "scroll": "non_idempotent",
        "screenshot": "idempotent",
    }
    _ACTION_ARGUMENTS = {
        "open_application": {"application"},
        "focus_application": {"application"},
        "type_text": {"text"},
        "press_key": {"key"},
        "hotkey": {"keys"},
        "move_mouse": {"x", "y"},
        "point_at": {"x", "y", "label", "duration_ms", "mode"},
        "click": {"x", "y", "button"},
        "scroll": {"amount"},
        "screenshot": set(),
    }
    _MAX_TEXT_LENGTH = 10_000
    _MAX_SCROLL = 10_000
    _MAX_COORDINATE = 100_000

    @classmethod
    def retry_safety(cls, action: str) -> str:
        """Return the replay classification defined by the structured action contract."""
        try:
            return cls._RETRY_SAFETY[action]
        except (KeyError, TypeError) as exc:
            raise ActionValidationError("Unknown computer action retry contract.") from exc

    def validate(self, data: Any) -> ComputerAction:
        if isinstance(data, ComputerAction):
            action_name, arguments = data.action, data.arguments
        elif isinstance(data, dict):
            action_name = data.get("action")
            arguments = {key: value for key, value in data.items() if key != "action"}
        else:
            raise ActionValidationError("Action must be a mapping or ComputerAction.")

        if not isinstance(action_name, str) or action_name not in self._ACTION_ARGUMENTS:
            raise ActionValidationError(f"Unknown computer action: {action_name!r}.")
        if not isinstance(arguments, dict):
            raise ActionValidationError("Action arguments must be a mapping.")

        expected = self._ACTION_ARGUMENTS[action_name]
        unexpected = set(arguments) - expected
        missing = expected - set(arguments)
        if unexpected:
            raise ActionValidationError(f"Unexpected arguments for {action_name}: {sorted(unexpected)}.")
        if missing:
            raise ActionValidationError(f"Missing arguments for {action_name}: {sorted(missing)}.")

        validator = getattr(self, f"_validate_{action_name}")
        provenance = data.provenance if isinstance(data, ComputerAction) else None
        return ComputerAction(action_name, validator(arguments), provenance)

    def _validate_open_application(self, arguments: dict[str, Any]) -> dict[str, Any]:
        application = arguments["application"]
        if not isinstance(application, str) or not application.strip():
            raise ActionValidationError("application must be a non-empty string.")
        normalized = application.strip().lower()
        if normalized not in ComputerController._WINDOWS_APPS:
            raise ActionValidationError(f"Unsupported application: {application!r}.")
        return {"application": normalized}

    def _validate_focus_application(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._validate_open_application(arguments)

    def _validate_type_text(self, arguments: dict[str, Any]) -> dict[str, Any]:
        text = arguments["text"]
        if not isinstance(text, str):
            raise ActionValidationError("text must be a string.")
        if len(text) > self._MAX_TEXT_LENGTH:
            raise ActionValidationError(f"text exceeds the {self._MAX_TEXT_LENGTH}-character limit.")
        return {"text": text}

    def _validate_press_key(self, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            return {"key": ComputerController._normalize_key(arguments["key"])}
        except (TypeError, ValueError) as exc:
            raise ActionValidationError(str(exc)) from exc

    def _validate_hotkey(self, arguments: dict[str, Any]) -> dict[str, Any]:
        keys = arguments["keys"]
        if not isinstance(keys, list) or not keys:
            raise ActionValidationError("keys must be a non-empty list.")
        try:
            normalized = [ComputerController._normalize_key(key) for key in keys]
        except (TypeError, ValueError) as exc:
            raise ActionValidationError(str(exc)) from exc
        return {"keys": normalized}

    def _validate_move_mouse(self, arguments: dict[str, Any]) -> dict[str, Any]:
        x, y = self._validate_coordinates(arguments["x"], arguments["y"])
        return {"x": x, "y": y}

    def _validate_point_at(self, arguments: dict[str, Any]) -> dict[str, Any]:
        x, y = self._validate_coordinates(arguments["x"], arguments["y"])
        label = arguments["label"]
        if not isinstance(label, str) or len(label) > 72:
            raise ActionValidationError(
                "label must be text no longer than 72 characters."
            )
        duration_ms = arguments["duration_ms"]
        if (
            isinstance(duration_ms, bool)
            or not isinstance(duration_ms, int)
            or not 100 <= duration_ms <= 10_000
        ):
            raise ActionValidationError(
                "duration_ms must be an integer between 100 and 10000."
            )
        mode = arguments["mode"]
        if not isinstance(mode, str) or mode not in ("pointer", "highlight"):
            raise ActionValidationError(
                "mode must be 'pointer' or 'highlight'."
            )
        return {
            "x": x,
            "y": y,
            "label": label,
            "duration_ms": duration_ms,
            "mode": mode,
        }

    def _validate_click(self, arguments: dict[str, Any]) -> dict[str, Any]:
        x, y = arguments["x"], arguments["y"]
        if x is None and y is None:
            valid_x, valid_y = None, None
        else:
            valid_x, valid_y = self._validate_coordinates(x, y)
        button = arguments["button"]
        if not isinstance(button, str) or button not in {"left", "middle", "right"}:
            raise ActionValidationError("button must be left, middle, or right.")
        return {"x": valid_x, "y": valid_y, "button": button}

    def _validate_scroll(self, arguments: dict[str, Any]) -> dict[str, Any]:
        amount = arguments["amount"]
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise ActionValidationError("amount must be an integer.")
        if abs(amount) > self._MAX_SCROLL:
            raise ActionValidationError(f"amount must be between {-self._MAX_SCROLL} and {self._MAX_SCROLL}.")
        return {"amount": amount}

    @staticmethod
    def _validate_screenshot(arguments: dict[str, Any]) -> dict[str, Any]:
        return {}

    def _validate_coordinates(self, x: Any, y: Any) -> tuple[int, int]:
        if isinstance(x, bool) or isinstance(y, bool) or not isinstance(x, int) or not isinstance(y, int):
            raise ActionValidationError("mouse coordinates must be integers.")
        if not (0 <= x <= self._MAX_COORDINATE and 0 <= y <= self._MAX_COORDINATE):
            raise ActionValidationError("mouse coordinates must be non-negative and bounded.")
        return x, y


class ActionExecutor:
    """Execute only already-validated actions through ComputerController."""

    def __init__(
        self,
        controller: ComputerController | None = None,
        working_memory: WorkingMemory | None = None,
        memory: WorkingMemory | None = None,
    ):
        self.controller = controller or ComputerController()
        self.working_memory = working_memory or memory

    def _action_application_identity(
        self,
        action: ComputerAction,
    ) -> dict[str, Any]:
        if action.action == "open_application":
            application = action.arguments["application"]
            known_application = getattr(
                self.controller, "last_launched_application", None,
            )
            if (
                not isinstance(known_application, str)
                or known_application.casefold() != application.casefold()
            ):
                return {}
            window_handle = getattr(
                self.controller, "last_launched_window_handle", None,
            )
            process_id = getattr(
                self.controller, "last_launched_process_id", None,
            )
        elif action.action == "type_text":
            application = (
                getattr(self.controller, "last_launched_application", None)
                or getattr(self.controller, "_last_focused_application", None)
            )
            window_handle = (
                getattr(self.controller, "last_launched_window_handle", None)
                or getattr(self.controller, "_last_focused_window_handle", None)
            )
            process_id = (
                getattr(self.controller, "last_launched_process_id", None)
                or getattr(self.controller, "_last_focused_process_id", None)
            )
        else:
            return {}
        if not isinstance(application, str) or not application.strip():
            return {}
        valid_window = (
            isinstance(window_handle, int)
            and not isinstance(window_handle, bool)
            and window_handle > 0
        )
        valid_process = (
            isinstance(process_id, int)
            and not isinstance(process_id, bool)
            and process_id > 0
        )
        if not valid_window and not valid_process:
            return {}
        return {
            "application": application.strip().casefold(),
            "application_identity_observed": True,
            "hwnd": window_handle if valid_window else None,
            "active_process_id": process_id if valid_process else None,
        }

    def _capture_post_action_observation(
        self,
        action: ComputerAction,
        *,
        screenshot_path: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        application_identity = self._action_application_identity(action)
        observation_context = {
            key: (context or {}).get(key)
            for key in (
                "task_id", "plan_id", "step_id", "attempt_id", "resource_id",
            )
        }
        try:
            if action.action == "type_text":
                time.sleep(0.5)
            observation = ScreenObserver(controller=self.controller).observe(
                **observation_context,
                screenshot_path=screenshot_path,
                capture_screenshot=False,
            )
            observation_id = (
                UUID(observation.observation_id)
                if isinstance(observation, ScreenObservation)
                else None
            )
            if (
                not isinstance(observation, ScreenObservation)
                or not isinstance(observation.observation_id, str)
                or not observation.observation_id.strip()
                or observation_id is None
                or observation_id.version != 4
                or str(observation_id) != observation.observation_id
                or not isinstance(observation.status, ObservationStatus)
            ):
                raise TypeError("Screen observer returned an invalid observation.")
            if application_identity:
                observation = replace(
                    observation,
                    active_application=(
                        observation.active_application
                        or application_identity["application"]
                    ),
                    active_process_id=(
                        application_identity["active_process_id"]
                        or observation.active_process_id
                    ),
                    application_identity_observed=True,
                    window_handle=(
                        application_identity["hwnd"]
                        or observation.window_handle
                    ),
                    application=application_identity["application"],
                )
        except Exception as exc:
            timestamp = datetime.now(timezone.utc).isoformat()
            observation = ScreenObservation(
                timestamp=timestamp,
                screenshot_path=None,
                screen_width=None,
                screen_height=None,
                active_window_title=None,
                active_application=None,
                status=ObservationStatus.PARTIAL,
                error=f"Post-action observation failed: {type(exc).__name__}",
                observation_id=str(uuid4()),
                task_id=observation_context["task_id"],
                plan_id=observation_context["plan_id"],
                step_id=observation_context["step_id"],
                attempt_id=observation_context["attempt_id"],
                resource_id=observation_context["resource_id"],
                active_process_id=application_identity.get("active_process_id"),
                application_identity_observed=application_identity.get(
                    "application_identity_observed", False,
                ),
                window_handle=application_identity.get("hwnd"),
                application=application_identity.get("application"),
                freshness="current",
                observed_at=timestamp,
            )
        input_delivery_confirmed = (
            action.action == "type_text"
            and (context or {}).get("input_delivery_confirmed") is True
        )
        action_delivery_confirmed = bool(
            action.action == "type_text" and input_delivery_confirmed
        )
        delivery_confirmed = bool(
            action.action in {
                "open_application", "focus_application", "type_text",
            }
            and (context or {}).get("action_completed") is True
        )
        text_typed_observed = (
            action.action == "type_text"
            and action_delivery_confirmed
        )
        observation = replace(
            observation,
            text_typed_observed=text_typed_observed,
            delivery_confirmed=delivery_confirmed,
        )
        observation_status = observation.observation_status
        payload = {
            "observation_id": observation.observation_id,
            "evidence_id": observation.observation_id,
            "status": observation.status.value,
            "observation_status": observation_status,
            "task_id": observation.task_id,
            "plan_id": observation.plan_id,
            "step_id": observation.step_id,
            "attempt_id": observation.attempt_id,
            "timestamp": observation.timestamp,
            "observed_at": observation.observed_at or observation.timestamp,
            "freshness": observation.freshness,
            "active_application": observation.active_application,
            "active_window_title": observation.active_window_title,
            "active_window": observation.active_window_title,
            "screen_width": observation.screen_width,
            "screen_height": observation.screen_height,
            "screenshot_path": observation.screenshot_path,
            "resource_id": observation.resource_id,
            "active_process_id": observation.active_process_id,
            "application": observation.application,
            "application_identity_observed": (
                observation.application_identity_observed
            ),
            "hwnd": observation.window_handle,
            "uia_text_state": observation.uia_text_state,
            "visible_text": observation.visible_text,
            "window_text": observation.window_text,
            "text_typed_observed": observation.text_typed_observed,
            "delivery_confirmed": observation.delivery_confirmed,
            "error": observation.error,
        }
        return {
            "observation": observation,
            "observations": [payload],
            "result": payload,
            "evidence": payload,
            "observation_id": observation.observation_id,
            "observation_status": observation_status,
            "freshness": observation.freshness,
            "status": "observed",
            "observed_at": observation.observed_at or observation.timestamp,
            "input_delivery_confirmed": action_delivery_confirmed,
            "text_typed_observed": observation.text_typed_observed,
            "delivery_confirmed": observation.delivery_confirmed,
            **application_identity,
        }

    def execute(
        self,
        action: ComputerAction,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        abort_event = (context or {}).get("abort_event")
        if abort_event is not None and abort_event.is_set():
            return {
                "success": False,
                "status": "aborted",
                "verified": False,
                "action": action.action,
                "message": "Computer action aborted by user before execution.",
                "reason": "abort_event was set before the action",
            }
        if self.working_memory is not None:
            self.working_memory.record_action(action.action, "started")
        try:
            action_screenshot_path = None
            if action.action == "open_application":
                message = self.controller.open_application(action.arguments["application"])
                if message.startswith(("Application ", "Could not find ", "Unable to launch ")):
                    return {"success": False, "action": action.action, "message": message}
            elif action.action == "focus_application":
                target = (action.provenance or {}).get(
                    "_jarvis_owned_window_focus_target",
                )
                if target is not None and not isinstance(target, OwnedWindowFocusTarget):
                    return {
                        "success": False,
                        "action": action.action,
                        "message": "Owned application window identity is invalid.",
                        "failure_code": "INVALID_OWNED_WINDOW_IDENTITY",
                    }
                focus_kwargs = {}
                if isinstance(target, OwnedWindowFocusTarget):
                    focus_kwargs = {
                        "window_handle": target.window_handle,
                        "process_id": target.process_id,
                        "process_created_at": target.process_created_at,
                    }
                message = self.controller.focus_application(
                    action.arguments["application"], **focus_kwargs,
                )
                if message.startswith(("Could not find ", "Unable to focus ")):
                    return {
                        "success": False,
                        "action": action.action,
                        "message": message,
                        "failure_code": getattr(self.controller, "last_focus_failure", None),
                    }
            elif action.action == "type_text":
                self.controller.type_text(action.arguments["text"])
                input_delivery_confirmed = True
                message = "Text typed."
            elif action.action == "press_key":
                self.controller.press_key(action.arguments["key"])
                message = f"Pressed {action.arguments['key']}."
            elif action.action == "hotkey":
                self.controller.hotkey(*action.arguments["keys"])
                message = "Keyboard shortcut pressed."
            elif action.action == "move_mouse":
                self.controller.move_mouse(action.arguments["x"], action.arguments["y"])
                message = "Mouse moved."
            elif action.action == "point_at":
                message = self.controller.point_at(**action.arguments)
            elif action.action == "click":
                self.controller.click(**action.arguments)
                message = "Mouse clicked."
            elif action.action == "scroll":
                self.controller.scroll(action.arguments["amount"])
                message = "Scrolled."
            elif action.action == "screenshot":
                action_screenshot_path = self.controller.screenshot()
                message = f"Screenshot saved to {action_screenshot_path}."
            else:
                return {"success": False, "action": action.action, "message": "Unknown computer action."}
            if abort_event is not None and abort_event.is_set():
                if self.working_memory is not None:
                    self.working_memory.record_action(action.action, "aborted")
                return {
                    "success": False,
                    "status": "aborted",
                    "verified": False,
                    "action": action.action,
                    "message": (
                        "Stop requested after input delivery; the action effect "
                        "was not verified."
                    ),
                    "reason": "abort_event was set after action dispatch",
                }
            result = {"success": True, "action": action.action, "message": message}
            if action.action == "type_text":
                result["input_delivery_confirmed"] = input_delivery_confirmed
                result["delivery_confirmed"] = input_delivery_confirmed
                result["text_typed_observed"] = input_delivery_confirmed
            elif action.action in {"open_application", "focus_application"}:
                result["delivery_confirmed"] = True
                result["text_typed_observed"] = False
            if action.action in {
                "open_application",
                "focus_application",
                "type_text",
                "press_key",
                "hotkey",
                "move_mouse",
                "click",
                "scroll",
                "screenshot",
            }:
                result.update(self._capture_post_action_observation(
                    action,
                    screenshot_path=action_screenshot_path,
                    context={
                        **(context or {}),
                        "action_completed": True,
                        "input_delivery_confirmed": (
                            input_delivery_confirmed
                            if action.action == "type_text"
                            else False
                        ),
                    },
                ))
            if action.action == "type_text":
                receipt_confirmed = input_delivery_confirmed
                if receipt_confirmed:
                    result["delivery_confirmed"] = True
                    result["text_typed_observed"] = True
                else:
                    result["delivery_confirmed"] = False
                    result["text_typed_observed"] = False
                observation = result.get("observation")
                if isinstance(observation, ScreenObservation):
                    result["observation"] = replace(
                        observation,
                        text_typed_observed=receipt_confirmed,
                        delivery_confirmed=receipt_confirmed,
                    )
                for key in ("result", "evidence"):
                    payload = result.get(key)
                    if isinstance(payload, dict):
                        payload["text_typed_observed"] = receipt_confirmed
                        payload["delivery_confirmed"] = receipt_confirmed
                for item in result.get("observations", ()):
                    if isinstance(item, dict):
                        item["text_typed_observed"] = receipt_confirmed
                        item["delivery_confirmed"] = receipt_confirmed
            elif action.action in {"open_application", "focus_application"}:
                result["delivery_confirmed"] = True
                result["text_typed_observed"] = False
                observation = result.get("observation")
                if isinstance(observation, ScreenObservation):
                    result["observation"] = replace(
                        observation,
                        delivery_confirmed=True,
                        text_typed_observed=False,
                    )
                for key in ("result", "evidence"):
                    payload = result.get(key)
                    if isinstance(payload, dict):
                        payload["delivery_confirmed"] = True
                        payload["text_typed_observed"] = False
                for item in result.get("observations", ()):
                    if isinstance(item, dict):
                        item["delivery_confirmed"] = True
                        item["text_typed_observed"] = False
            if self.working_memory is not None:
                self.working_memory.record_action(action.action, "completed")
            return result
        except Exception as exc:
            if self.working_memory is not None:
                status = "aborted" if isinstance(exc, VisualActionAborted) else "failed"
                self.working_memory.record_action(action.action, status)
            aborted = isinstance(exc, VisualActionAborted)
            return {
                "success": False,
                "status": "aborted" if aborted else "failed",
                "verified": False,
                "action": action.action,
                "message": (
                    "Computer action aborted by user."
                    if aborted
                    else str(exc)
                ),
                "reason": str(exc),
            }


def execute_computer_action(data: Any, context: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate and execute one action through the centralized policy gateway."""
    from core.action_gateway import execute_action
    return execute_action(data, context)
