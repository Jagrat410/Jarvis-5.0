"""Conservative execution policy for structured JARVIS computer actions."""

from dataclasses import dataclass
from enum import Enum
import re
from typing import Any

from core.computer_actions import ComputerAction
from core.computer_control import ComputerController
from core.working_memory import WorkingMemory


_CONSEQUENTIAL_TERMS = {
    "buy",
    "checkout",
    "confirm",
    "delete",
    "pay",
    "payment",
    "publish",
    "purchase",
    "remove",
    "send",
    "submit",
    "transfer",
}

_DESTRUCTIVE_SHORTCUTS = {
    "alt+f4",
    "ctrl+alt+delete",
    "ctrl+shift+delete",
    "ctrl+shift+w",
    "command+q",
    "meta+q",
}


def has_consequential_intent(*values: Any) -> bool:
    """Match consequential words as complete terms, not incidental substrings."""
    for value in values:
        if not isinstance(value, str):
            continue
        words = set(re.findall(r"[a-z0-9]+", value.casefold()))
        if words & _CONSEQUENTIAL_TERMS:
            return True
    return False


def is_destructive_shortcut(action_type: str, arguments: dict[str, Any]) -> bool:
    if action_type == "press_key":
        key = arguments.get("key")
        return isinstance(key, str) and key.casefold().replace(" ", "") in {
            "delete",
            "backspace",
            "alt+f4",
            "ctrl+alt+delete",
            "ctrl+shift+delete",
        }
    if action_type != "hotkey":
        return False
    keys = arguments.get("keys")
    if isinstance(keys, (list, tuple)):
        shortcut = "+".join(str(key).strip().casefold() for key in keys)
    elif isinstance(keys, str):
        shortcut = keys.strip().casefold()
    else:
        return False
    return shortcut.replace(" ", "") in _DESTRUCTIVE_SHORTCUTS


class ExecutionRisk(str, Enum):
    SAFE = "safe"
    CONFIRMATION_REQUIRED = "confirmation_required"
    DENIED = "denied"


class PolicyDecision(str, Enum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    DENY = "deny"


@dataclass(frozen=True)
class ExecutionPolicyResult:
    decision: PolicyDecision
    risk: ExecutionRisk
    reason: str
    action_type: str
    application: str | None = None
    target: str | None = None
    reversible: bool = False
    policy_rule: str = ""


class ExecutionPolicy:
    """Decide whether a structured action may proceed before validation."""

    TRUSTED_APPLICATIONS = {"notepad", "wordpad", "calculator", "vscode"}

    def __init__(
        self,
        working_memory: WorkingMemory | None = None,
        memory: WorkingMemory | None = None,
        *,
        enabled: bool = True,
    ) -> None:
        self.working_memory = working_memory or memory
        self.enabled = enabled

    def evaluate(self, action: ComputerAction | dict[str, Any], context: dict[str, Any] | None = None) -> ExecutionPolicyResult:
        result = self._evaluate(action, context)
        if self.working_memory is not None:
            self.working_memory.record_policy_decision(result.action_type, result.decision.value, result.reason)
        return result

    def _evaluate(self, action: ComputerAction | dict[str, Any], context: dict[str, Any] | None = None) -> ExecutionPolicyResult:
        context = context or {}
        if isinstance(action, ComputerAction):
            action_type, arguments = action.action, action.arguments
        elif isinstance(action, dict):
            action_type = action.get("action")
            arguments = {key: value for key, value in action.items() if key != "action"}
        else:
            return self._deny("", "Unknown action types are denied by default.", "unknown_action")

        if not isinstance(action_type, str):
            return self._deny("", "Unknown action types are denied by default.", "unknown_action")
        if not self.enabled:
            return self._deny(
                action_type,
                "Real computer execution is disabled for this session.",
                "real_session_disabled",
            )
        if action_type in {"click", "type_text", "press_key", "hotkey"}:
            if (
                has_consequential_intent(
                    context.get("intent"),
                    context.get("target"),
                    context.get("label"),
                    context.get("description"),
                    context.get("expected_outcome"),
                )
                or is_destructive_shortcut(action_type, arguments)
            ):
                if context.get("confirmation_granted") is True and context.get("confirmation_id"):
                    return self._allow(
                        action_type,
                        "Explicit user confirmation granted for a consequential action.",
                        application=str(context.get("application")) if context.get("application") else None,
                        target=str(context.get("target")) if context.get("target") else None,
                        reversible=False,
                        rule="explicit_user_confirmation",
                    )
                return self._confirm(
                    action_type,
                    "Consequential targets and destructive shortcuts require explicit user confirmation.",
                    rule="consequential_action",
                )
        if action_type == "open_application":
            application = str(arguments.get("application", "")).strip().lower()
            if application not in self.TRUSTED_APPLICATIONS:
                if context.get("confirmation_granted") is True and context.get("confirmation_id"):
                    return self._allow(
                        action_type,
                        "Explicit user confirmation granted for this application launch.",
                        application=application,
                        reversible=True,
                        rule="explicit_user_confirmation",
                    )
                return self._confirm(action_type, "Application is not in the trusted application policy.", application, "untrusted_application")
            return self._allow(
                action_type,
                "Explicitly allowlisted application launch.",
                application=application,
                reversible=True,
                rule="trusted_application_launch",
            )
        if action_type == "focus_application":
            application = str(arguments.get("application", "")).strip().lower()
            if context.get("focus_recovery") is True and self._trusted_application(application):
                return self._allow(
                    action_type,
                    "Focus recovery is limited to the task's trusted expected application.",
                    application=application,
                    reversible=True,
                    rule="task_bound_focus_recovery",
                )
            return self._deny(
                action_type,
                "Focus recovery is only allowed for a trusted task-bound application.",
                "untrusted_focus_recovery",
            )
        if action_type in {"screenshot", "move_mouse", "point_at", "scroll"}:
            return self._allow(action_type, "Bounded reversible desktop action.", reversible=True, rule="bounded_reversible_action")
        if action_type == "click":
            if context.get("confirmation_granted") is True and context.get("confirmation_id"):
                return self._allow(
                    action_type,
                    "Explicit user confirmation granted for this click.",
                    application=str(context.get("application")) if context.get("application") else None,
                    target=context.get("target"),
                    reversible=False,
                    rule="explicit_user_confirmation",
                )
            if context.get("origin") == "vision" and self._trusted_application(context.get("application")):
                return self._allow(
                    action_type,
                    "Validated vision target in a trusted application.",
                    application=str(context.get("application")),
                    target=context.get("target"),
                    reversible=False,
                    rule="trusted_vision_click",
                )
            return self._confirm(action_type, "Clicks require explicit vision provenance in a trusted application.", rule="unprovenanced_click")
        if action_type in {"type_text", "press_key", "hotkey"}:
            if context.get("confirmation_granted") is True and context.get("confirmation_id"):
                return self._allow(
                    action_type,
                    "Explicit user confirmation granted for this pending action.",
                    reversible=False,
                    rule="explicit_user_confirmation",
                )
            return self._confirm(action_type, "This action may modify application state.", rule="state_changing_input")
        return self._deny(action_type, "Unknown action types are denied by default.", "unknown_action")

    def _trusted_application(self, application: Any) -> bool:
        if not isinstance(application, str):
            return False
        name = application.strip().lower()
        if name in self.TRUSTED_APPLICATIONS:
            return True
        return name in {
            "calc",
            "code",
            "code.exe",
            "vs code",
            "visual studio code",
            "vscode.exe",
        }

    @staticmethod
    def _allow(
        action_type: str,
        reason: str,
        application: str | None = None,
        target: str | None = None,
        reversible: bool = False,
        rule: str = "",
    ) -> ExecutionPolicyResult:
        return ExecutionPolicyResult(
            PolicyDecision.ALLOW,
            ExecutionRisk.SAFE,
            reason,
            action_type,
            application,
            target,
            reversible,
            rule,
        )

    @staticmethod
    def _confirm(action_type: str, reason: str, application: str | None = None, rule: str = "") -> ExecutionPolicyResult:
        return ExecutionPolicyResult(PolicyDecision.CONFIRM, ExecutionRisk.CONFIRMATION_REQUIRED, reason, action_type, application, None, False, rule)

    @staticmethod
    def _deny(action_type: str, reason: str, rule: str) -> ExecutionPolicyResult:
        return ExecutionPolicyResult(PolicyDecision.DENY, ExecutionRisk.DENIED, reason, action_type, None, None, False, rule)
