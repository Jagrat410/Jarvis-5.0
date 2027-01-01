"""Single policy/validation/execution boundary for JARVIS computer actions."""

from copy import deepcopy
from dataclasses import dataclass, replace
import secrets
from typing import Any, Callable

from core import confirm
from core.computer_actions import (
    ActionExecutor,
    ActionValidationError,
    ActionValidator,
    ComputerController,
    ComputerAction,
    OwnedWindowFocusTarget,
)
from core.execution_policy import ExecutionPolicy, ExecutionPolicyResult, PolicyDecision
from core.jarvis_test_resources import OwnedResourceRegistry
from core.screen_observer import ScreenObservation, ScreenObserver
from core.working_memory import WorkingMemory
from core.verifier import ActionVerifier
from core.window_oracle import WindowOracle
from core.visual_loop import (
    VisualExecutionLoop,
    begin_abortable_task,
    end_abortable_task,
    raise_if_aborted,
)


@dataclass(frozen=True)
class ActionGatewayResult:
    success: bool
    status: str
    message: str
    action: ComputerAction | None = None
    policy: ExecutionPolicyResult | None = None
    result: dict[str, Any] | None = None


class ActionGateway:
    """The only gateway through which model/planner-driven computer actions execute."""

    def __init__(
        self,
        *,
        policy: ExecutionPolicy | None = None,
        validator: ActionValidator | None = None,
        executor: ActionExecutor | None = None,
        working_memory: WorkingMemory | None = None,
        memory: WorkingMemory | None = None,
        verifier: ActionVerifier | None = None,
        window_oracle: WindowOracle | None = None,
        screen_observer: ScreenObserver | None = None,
    ) -> None:
        self.policy = policy or ExecutionPolicy()
        self.validator = validator or ActionValidator()
        self.executor = executor or ActionExecutor()
        self.working_memory = working_memory or memory
        # The built-in executor is a real desktop path and is verified by
        # default. Injected executors may be simulations or domain-specific
        # adapters; they can opt into this same check by supplying a verifier.
        self.verifier = verifier or (
            ActionVerifier() if executor is None else None
        )
        self.window_oracle = window_oracle if window_oracle is not None else WindowOracle()
        self._window_oracle_requested = window_oracle is not None
        self._uses_builtin_executor = executor is None
        self.screen_observer = screen_observer

    def request_confirmed_external(
        self,
        action_name: str,
        details: str,
        callback: Callable[[], Any],
    ) -> ActionGatewayResult:
        """Queue an external side effect behind an explicit HUD confirmation.

        This intentionally has no model-controlled confirmation flag. The
        callback is retained only by ``core.confirm`` and cannot run unless
        the user approves the HUD prompt.
        """
        name = str(action_name or "").strip()
        if not name or not callable(callback):
            return ActionGatewayResult(
                False,
                "validation_failed",
                "A named external action and callable handler are required.",
            )
        if confirm.pending_title():
            return ActionGatewayResult(
                False,
                "confirmation_pending",
                "Another action is already awaiting HUD confirmation; nothing was executed.",
            )

        def execute_after_confirmation() -> str:
            result = callback()
            return str(result or "External action completed.")

        pending = confirm.request(
            key=f"external-{name[:48]}",
            title=f"Confirm {name}",
            detail=str(details or "External side effect requested.")[:1000],
            run=execute_after_confirmation,
        )
        if pending.startswith("[CONFIRMATION_PENDING]"):
            return ActionGatewayResult(False, "confirmation_pending", pending)
        return ActionGatewayResult(False, "confirmation_unavailable", pending)

    def _capture_screen_observation(
        self,
        observation_context: dict[str, Any],
    ) -> ScreenObservation | None:
        try:
            observer = self.screen_observer or ScreenObserver(
                controller=getattr(self.executor, "controller", None),
                working_memory=self.working_memory,
            )
            observation = observer.observe(
                **observation_context,
                capture_screenshot=False,
            )
        except Exception:
            return None
        return observation if isinstance(observation, ScreenObservation) else None

    @staticmethod
    def _observation_delta(
        before: ScreenObservation | None,
        after: ScreenObservation | None,
    ) -> list[str]:
        if before is None or after is None:
            return []
        fields = (
            "active_window_title",
            "active_application",
            "window_handle",
            "visible_text",
            "uia_text_state",
        )
        return [
            field
            for field in fields
            if getattr(before, field) != getattr(after, field)
        ]

    def execute(
        self,
        action: ComputerAction | dict[str, Any],
        context: dict[str, Any] | None = None,
        *,
        owned_window_focus_target: OwnedWindowFocusTarget | None = None,
    ) -> ActionGatewayResult:
        authorization = self.authorize(action, context)
        if not authorization.success:
            if (
                authorization.policy is not None
                and authorization.policy.policy_rule == "consequential_action"
                and authorization.policy.decision == PolicyDecision.CONFIRM
            ):
                if confirm.pending_title():
                    return ActionGatewayResult(
                        False,
                        "confirmation_pending",
                        "Another action is already awaiting HUD confirmation; nothing was executed.",
                        action=authorization.action,
                        policy=authorization.policy,
                    )
                confirmation_id = secrets.token_urlsafe(24)
                pending_action = deepcopy(action)
                confirmed_context = dict(context or {})
                confirmed_context.update(
                    confirmation_granted=True,
                    confirmation_id=confirmation_id,
                )

                def execute_after_confirmation() -> str:
                    result = self.execute(pending_action, confirmed_context)
                    return result.message

                pending = confirm.request(
                    key=f"gateway-{authorization.policy.action_type}",
                    title=f"Confirm {authorization.policy.action_type.replace('_', ' ')}",
                    detail=authorization.policy.reason,
                    run=execute_after_confirmation,
                )
                if pending.startswith("[CONFIRMATION_PENDING]"):
                    return ActionGatewayResult(
                        False,
                        "confirmation_pending",
                        pending,
                        action=authorization.action,
                        policy=authorization.policy,
                    )
            return authorization
        validated = authorization.action
        if validated is None:
            return ActionGatewayResult(
                False, "authorization_failed",
                "Action authorization returned no validated action.",
                policy=authorization.policy,
            )
        if owned_window_focus_target is not None:
            target_valid = (
                isinstance(owned_window_focus_target, OwnedWindowFocusTarget)
                and isinstance(
                    owned_window_focus_target.ownership,
                    OwnedResourceRegistry,
                )
            )
            resource = (
                owned_window_focus_target.ownership.get_resource(
                    owned_window_focus_target.resource_id,
                )
                if target_valid
                else None
            )
            metadata = resource.metadata or {} if resource is not None else {}
            if (
                validated.action != "focus_application"
                or not target_valid
                or resource is None
                or resource.resource_type != "process"
                or isinstance(owned_window_focus_target.process_id, bool)
                or not isinstance(owned_window_focus_target.process_id, int)
                or isinstance(owned_window_focus_target.window_handle, bool)
                or not isinstance(owned_window_focus_target.window_handle, int)
                or isinstance(owned_window_focus_target.process_created_at, bool)
                or not isinstance(
                    owned_window_focus_target.process_created_at,
                    (int, float),
                )
                or resource.task_id != owned_window_focus_target.task_id
                or resource.plan_id != owned_window_focus_target.plan_id
                or not owned_window_focus_target.ownership.owns_resource(
                    owned_window_focus_target.resource_id,
                    task_id=owned_window_focus_target.task_id,
                    plan_id=owned_window_focus_target.plan_id,
                )
                or metadata.get("pid") != owned_window_focus_target.process_id
                or metadata.get("created_at")
                != owned_window_focus_target.process_created_at
                or metadata.get("window_handle")
                != owned_window_focus_target.window_handle
                or owned_window_focus_target.ownership.process_identity_status(
                    owned_window_focus_target.resource_id,
                    owned_window_focus_target.process_id,
                ) != "valid"
            ):
                return ActionGatewayResult(
                    False, "authorization_failed",
                    "Owned-window focus target is invalid for this action.",
                    action=validated,
                    policy=authorization.policy,
                )
            provenance = dict(validated.provenance or {})
            provenance["_jarvis_owned_window_focus_target"] = (
                owned_window_focus_target
            )
            validated = replace(validated, provenance=provenance)

        window_snapshot = None
        oracle_active = (
            validated.action in {"open_application", "focus_application"}
            and bool(getattr(self.window_oracle, "available", False))
            and (
                self._window_oracle_requested
                or self._uses_builtin_executor
                or isinstance(
                    getattr(self.executor, "controller", None),
                    ComputerController,
                )
            )
        )
        if oracle_active:
            window_snapshot_error = None
            try:
                # This must be the last observation before the executor call.
                window_snapshot = self.window_oracle.capture_window_snapshot()
            except Exception as exc:
                window_snapshot_error = (
                    f"{type(exc).__name__}: {exc}"
                )
                window_snapshot = None
        else:
            window_snapshot_error = None

        observation_context = {
            key: (context or {}).get(key)
            for key in ("task_id", "plan_id", "step_id", "attempt_id", "resource_id")
        }
        observe_ui_state = (
            validated.action in {"click", "type_text", "press_key", "hotkey", "scroll"}
            and (
                self.screen_observer is not None
                or self._uses_builtin_executor
                or isinstance(getattr(self.executor, "controller", None), ComputerController)
            )
        )
        pre_action_observation = None
        if observe_ui_state:
            pre_action_observation = self._capture_screen_observation(
                observation_context
            )

        try:
            result = (
                self.executor.execute(validated, context)
                if isinstance(self.executor, ActionExecutor)
                else self.executor.execute(validated)
            )
        except Exception as exc:  # defensive boundary; executor should already handle failures
            failure_result: dict[str, Any] = {
                "success": False,
                "verified": False,
                "failure_code": "EXECUTION_FAILED",
            }
            if oracle_active:
                try:
                    verification = self.window_oracle.verify_launch_or_focus(
                        window_snapshot,
                        validated.arguments["application"],
                        timeout=0.5,
                        poll_interval=0.1,
                        action=validated.action,
                    )
                    failure_result["window_verification"] = (
                        verification.as_dict()
                        if hasattr(verification, "as_dict")
                        else dict(verification)
                    )
                except Exception as verify_exc:
                    failure_result["window_verification"] = {
                        "verified": False,
                        "method": "none",
                        "reason": (
                            f"execution raised {type(exc).__name__}; "
                            f"verification raised {type(verify_exc).__name__}"
                        ),
                    }
            if observe_ui_state:
                post_action_observation = self._capture_screen_observation(
                    observation_context
                )
                changed_fields = self._observation_delta(
                    pre_action_observation,
                    post_action_observation,
                )
                failure_result.update({
                    "pre_action_observation": pre_action_observation,
                    "post_action_observation": post_action_observation,
                    "ui_verification": {
                        "verified": False,
                        "changed": bool(changed_fields),
                        "method": "none",
                        "changed_fields": changed_fields,
                        "reason": (
                            "action execution raised before its effect "
                            "could be verified"
                        ),
                    },
                })
                return ActionGatewayResult(
                    False,
                    "execution_failed",
                    f"Action execution failed: {exc}",
                    action=validated,
                    policy=authorization.policy,
                    result=failure_result,
                )
            return ActionGatewayResult(
                False,
                "execution_failed",
                f"Action execution failed: {exc}",
                action=validated,
                policy=authorization.policy,
                result=failure_result,
            )
        if observe_ui_state:
            post_action_observation = result.get("observation")
            if not isinstance(post_action_observation, ScreenObservation):
                post_action_observation = self._capture_screen_observation(
                    observation_context
                )
            if not isinstance(post_action_observation, ScreenObservation):
                post_action_observation = None
            result["pre_action_observation"] = pre_action_observation
            result["post_action_observation"] = post_action_observation
            changed_fields = self._observation_delta(
                pre_action_observation,
                post_action_observation,
            )
            action_was_successful = result.get("success") is True
            ui_verification = {
                "verified": action_was_successful and bool(changed_fields),
                "changed": bool(changed_fields),
                "method": "observation_state_delta" if changed_fields else "none",
                "changed_fields": changed_fields,
                "reason": (
                    "observable screen/UI state changed after the action"
                    if changed_fields
                    else "no observable screen/UI state change was confirmed"
                ),
            }
            result["ui_verification"] = ui_verification
            result["verified"] = ui_verification["verified"]
            if action_was_successful and not ui_verification["verified"]:
                result["success"] = False
                result["failure_code"] = "VERIFICATION_FAILED"
                result["message"] = (
                    "The action was sent, but no visible screen/UI state change "
                    "could be confirmed. "
                    f"Diagnostic: {ui_verification['reason']}"
                )
        if oracle_active:
            execution_succeeded = result.get("success") is True
            try:
                if window_snapshot is None:
                    raise RuntimeError(
                        window_snapshot_error
                        or "before-action window snapshot unavailable"
                    )
                verification = self.window_oracle.verify_launch_or_focus(
                    window_snapshot,
                    validated.arguments["application"],
                    timeout=4.0,
                    poll_interval=0.15,
                    action=validated.action,
                )
                verification = (
                    verification.as_dict()
                    if hasattr(verification, "as_dict")
                    else dict(verification)
                )
            except Exception as exc:
                verification = {
                    "verified": False,
                    "method": "none",
                    "matched_hwnd": None,
                    "matched_title": None,
                    "matched_process": None,
                    "new_hwnds": [],
                    "elapsed_ms": 0,
                    "reason": type(exc).__name__,
                }
            result["window_verification"] = verification
            result["verified"] = verification.get("verified") is True
            if not result["verified"]:
                primary_verification = dict(verification)
                fallback = self._fallback_window_verification(
                    window_snapshot,
                    validated.arguments["application"],
                    validated.action,
                )
                result["primary_window_verification"] = primary_verification
                result["fallback_verification"] = fallback
                if fallback.get("verified") is True:
                    result["window_verification"] = fallback
                    result["verified"] = True
            if execution_succeeded and not result["verified"]:
                result["success"] = False
                result["failure_code"] = "VERIFICATION_FAILED"
                result["message"] = (
                    "The action was sent, but no matching Win32 window-state "
                    "change could be confirmed. Diagnostic: "
                    f"{result.get('fallback_verification', {}).get('reason') or verification.get('reason', 'unknown')}"
                )
        elif (
            not oracle_active
            and self.verifier is not None
            and result.get("success") is True
            and validated.action in {"open_application", "focus_application"}
        ):
            try:
                verification = self.verifier.verify_ui(
                    validated.arguments["application"],
                )
            except Exception as exc:
                verification = {
                    "verified": False,
                    "status": "error",
                    "reason": type(exc).__name__,
                }
            result["ui_verification"] = verification
            result["verified"] = verification["verified"] is True
            if not verification["verified"]:
                result["success"] = False
                result["failure_code"] = "VERIFICATION_FAILED"
                result["message"] = (
                    "The action was sent, but its window could not be "
                    "confirmed by visual and accessibility checks."
                )
        if result.get("success") and validated.action in {
            "open_application", "focus_application", "type_text",
        }:
            identity_resolver = getattr(
                self.executor, "_action_application_identity", None,
            )
            if callable(identity_resolver):
                application_identity = identity_resolver(validated)
                if application_identity:
                    result.update(application_identity)
        if result.get("success") is True and validated.action in {
            "open_application", "focus_application", "type_text",
        }:
            if validated.action == "type_text":
                result["text_typed_observed"] = True
                result["delivery_confirmed"] = True
                result["input_delivery_confirmed"] = True
            elif validated.action in {"open_application", "focus_application"}:
                result["delivery_confirmed"] = True
                result["text_typed_observed"] = False
        observation = result.get("observation")
        if isinstance(observation, ScreenObservation):
            identity = context or {}
            observation = replace(
                observation,
                task_id=identity.get("task_id") or observation.task_id,
                plan_id=identity.get("plan_id") or observation.plan_id,
                step_id=identity.get("step_id") or observation.step_id,
                attempt_id=identity.get("attempt_id") or observation.attempt_id,
                resource_id=identity.get("resource_id") or observation.resource_id,
            )
            if validated.action == "type_text":
                observation = replace(
                    observation,
                    text_typed_observed=result.get("success") is True,
                    delivery_confirmed=result.get("success") is True,
                )
                result["text_typed_observed"] = result.get("success") is True
                result["delivery_confirmed"] = result.get("success") is True
            elif validated.action in {"open_application", "focus_application"}:
                receipt = result.get("delivery_confirmed") is True
                observation = replace(
                    observation,
                    delivery_confirmed=receipt,
                    text_typed_observed=False,
                )
                result["delivery_confirmed"] = receipt
                result["text_typed_observed"] = False
            result["observation"] = observation
            result["observation_id"] = observation.observation_id
            result["observation_status"] = observation.observation_status
            result["freshness"] = observation.freshness
            result["observed_at"] = (
                observation.observed_at or observation.timestamp
            )
            result["observations"] = [{
                "observation_id": observation.observation_id,
                "evidence_id": observation.observation_id,
                "status": observation.status.value,
                "observation_status": observation.observation_status,
                "freshness": observation.freshness,
                "task_id": observation.task_id,
                "plan_id": observation.plan_id,
                "step_id": observation.step_id,
                "attempt_id": observation.attempt_id,
                "timestamp": observation.timestamp,
                "observed_at": observation.observed_at or observation.timestamp,
                "active_application": observation.active_application,
                "active_window_title": observation.active_window_title,
                "application": observation.application,
                "application_identity_observed": (
                    observation.application_identity_observed
                ),
                "window_handle": observation.window_handle,
                "active_process_id": observation.active_process_id,
                "resource_id": observation.resource_id,
                "screen_width": observation.screen_width,
                "screen_height": observation.screen_height,
                "uia_text_state": observation.uia_text_state,
                "visible_text": observation.visible_text,
                "window_text": observation.window_text,
                "text_typed_observed": observation.text_typed_observed,
                "delivery_confirmed": observation.delivery_confirmed,
                "error": observation.error,
            }]
            for key in ("result", "evidence"):
                payload = result.get(key)
                if isinstance(payload, dict):
                    payload.update({
                        "observation_id": observation.observation_id,
                        "evidence_id": observation.observation_id,
                        "observation_status": observation.observation_status,
                        "freshness": observation.freshness,
                        "task_id": observation.task_id,
                        "plan_id": observation.plan_id,
                        "step_id": observation.step_id,
                        "attempt_id": observation.attempt_id,
                        "observed_at": observation.observed_at or observation.timestamp,
                        "text_typed_observed": observation.text_typed_observed,
                        "delivery_confirmed": observation.delivery_confirmed,
                    })
            memory = self.working_memory or getattr(
                self.executor, "working_memory", None,
            )
            if memory is not None:
                memory.update_observation(observation)
        if not result.get("success"):
            if self.working_memory is not None:
                action_status = (
                    "unverified"
                    if result.get("failure_code") == "VERIFICATION_FAILED"
                    else "failed"
                )
                self.working_memory.record_action(validated.action, action_status)
            verification_failed = (
                result.get("failure_code") == "VERIFICATION_FAILED"
            )
            status = "aborted" if result.get("status") == "aborted" else (
                "verification_failed" if verification_failed else "execution_failed"
            )
            return ActionGatewayResult(
                False,
                status,
                str(result.get("message", "Action execution failed.")),
                action=validated,
                policy=authorization.policy,
                result=result,
            )
        if self.working_memory is not None:
            self.working_memory.record_action(validated.action, "completed")
        return ActionGatewayResult(
            True,
            "executed",
            str(result.get("message", "Action completed.")),
            action=validated,
            policy=authorization.policy,
            result=result,
        )

    def _fallback_window_verification(
        self,
        before_snapshot,
        target: str,
        action: str,
    ) -> dict[str, Any]:
        """Do a final bounded Win32/foreground check before returning an inconclusive result."""
        try:
            if before_snapshot is not None:
                polled = self.window_oracle.verify_launch_or_focus(
                    before_snapshot,
                    target,
                    timeout=0.75,
                    poll_interval=0.15,
                    action=action,
                )
                polled_data = (
                    polled.as_dict() if hasattr(polled, "as_dict") else dict(polled)
                )
                if polled_data.get("verified") is True:
                    return {
                        **polled_data,
                        "method": f"fallback_{polled_data.get('method', 'window_oracle')}",
                    }

            current = self.window_oracle.capture_window_snapshot()
            foreground = current.windows.get(current.foreground_hwnd)
            if foreground is not None and self.window_oracle.matches_target_identity(
                foreground.title,
                foreground.process_name,
                target,
            ):
                return {
                    "verified": True,
                    "method": "fallback_foreground_window",
                    "matched_hwnd": foreground.hwnd,
                    "matched_title": foreground.title or None,
                    "matched_process": foreground.process_name or None,
                    "new_hwnds": [],
                    "elapsed_ms": 0,
                    "reason": "the current foreground window matches the requested application",
                }

            observer = self.screen_observer or ScreenObserver(
                controller=getattr(self.executor, "controller", None),
                working_memory=self.working_memory,
            )
            active_window = observer.get_active_window()
            if self.window_oracle.matches_target_identity(
                getattr(active_window, "title", None),
                getattr(active_window, "application", None),
                target,
            ):
                return {
                    "verified": True,
                    "method": "fallback_foreground_observation",
                    "matched_hwnd": getattr(active_window, "window_handle", None),
                    "matched_title": getattr(active_window, "title", None),
                    "matched_process": getattr(active_window, "application", None),
                    "new_hwnds": [],
                    "elapsed_ms": 0,
                    "reason": "the active-window observation matches the requested application",
                }
            return {
                "verified": False,
                "method": "fallback_none",
                "matched_hwnd": foreground.hwnd if foreground else None,
                "matched_title": foreground.title if foreground else None,
                "matched_process": foreground.process_name if foreground else None,
                "new_hwnds": [],
                "elapsed_ms": 0,
                "reason": "bounded re-poll and foreground observation found no matching target window",
            }
        except Exception as exc:
            return {
                "verified": False,
                "method": "fallback_error",
                "matched_hwnd": None,
                "matched_title": None,
                "matched_process": None,
                "new_hwnds": [],
                "elapsed_ms": 0,
                "reason": f"fallback verification failed ({type(exc).__name__})",
            }

    def execute_sequence(
        self,
        actions: list[ComputerAction | dict[str, Any]],
        context: dict[str, Any] | None = None,
        *,
        on_status=None,
        visual_loop: VisualExecutionLoop | None = None,
    ) -> dict[str, Any]:
        """Execute one policy-checked, observed, verified action at a time."""
        if not isinstance(actions, list) or not actions:
            return {
                "success": False,
                "status": "validation_failed",
                "verified": False,
                "completed_steps": 0,
                "reason": "actions must be a non-empty list",
                "steps": [],
            }

        event = begin_abortable_task()
        loop = visual_loop or VisualExecutionLoop()
        step_results: list[dict[str, Any]] = []
        try:
            for index, action in enumerate(actions, start=1):
                if event.is_set():
                    return {
                        "success": False,
                        "status": "aborted",
                        "verified": False,
                        "aborted": True,
                        "completed_steps": len(step_results),
                        "reason": f"stop requested before step {index}",
                        "steps": step_results,
                    }

                call_result: ActionGatewayResult | None = None

                def execute_one(action=action):
                    nonlocal call_result
                    raise_if_aborted(event)
                    step_context = dict(context or {})
                    step_context.update(
                        abort_event=event,
                        step_id=index,
                        step_total=len(actions),
                    )
                    call_result = self.execute(action, step_context)
                    return call_result.message

                try:
                    validated = self.validator.validate(action)
                    step_name = validated.action.replace("_", " ")
                except ActionValidationError:
                    step_name = f"action {index}"

                visual_result = loop.execute(
                    execute_one,
                    abort=event,
                    on_status=lambda message, i=index, n=len(actions): (
                        on_status(f"Step {i}/{n}: {message}")
                        if callable(on_status)
                        else None
                    ),
                    step_name=step_name,
                    manage_abort=False,
                )
                if call_result is None:
                    result_status = "aborted" if visual_result.aborted else "not_executed"
                    step_result = {
                        "success": False,
                        "status": result_status,
                        "verified": False,
                        "action": step_name,
                        "reason": visual_result.reason,
                        "screen_changed": (
                            visual_result.metadata or {}
                        ).get("screen_changed"),
                        "frame_delta": (
                            visual_result.metadata or {}
                        ).get("frame_delta"),
                    }
                elif not call_result.success:
                    step_result = {
                        "success": False,
                        "status": call_result.status,
                        "verified": False,
                        "action": (
                            call_result.action.action
                            if call_result.action is not None
                            else step_name
                        ),
                        "reason": call_result.message,
                        "screen_changed": (
                            visual_result.metadata or {}
                        ).get("screen_changed"),
                        "frame_delta": (
                            visual_result.metadata or {}
                        ).get("frame_delta"),
                    }
                else:
                    step_verified = visual_result.verified and not visual_result.aborted
                    step_result = {
                        "success": step_verified,
                        "status": "verified" if step_verified else (
                            "aborted" if visual_result.aborted else "unverified"
                        ),
                        "verified": step_verified,
                        "action": (
                            call_result.action.action
                            if call_result.action is not None
                            else step_name
                        ),
                        "reason": visual_result.reason,
                        "screen_changed": (
                            visual_result.metadata or {}
                        ).get("screen_changed"),
                        "frame_delta": (
                            visual_result.metadata or {}
                        ).get("frame_delta"),
                    }
                step_results.append(step_result)

                if visual_result.aborted or step_result["status"] == "aborted":
                    return {
                        "success": False,
                        "status": "aborted",
                        "verified": False,
                        "aborted": True,
                        "completed_steps": len(step_results) - 1,
                        "reason": visual_result.reason,
                        "steps": step_results,
                    }
                if not step_result["success"]:
                    return {
                        "success": False,
                        "status": step_result["status"],
                        "verified": False,
                        "aborted": False,
                        "completed_steps": len(step_results) - 1,
                        "reason": step_result["reason"],
                        "steps": step_results,
                    }

            return {
                "success": True,
                "status": "verified",
                "verified": True,
                "aborted": False,
                "completed_steps": len(step_results),
                "reason": "all steps were verified",
                "steps": step_results,
            }
        finally:
            end_abortable_task()

    def authorize(
        self,
        action: ComputerAction | dict[str, Any],
        context: dict[str, Any] | None = None,
    ) -> ActionGatewayResult:
        """Apply policy and structural validation without executing the action."""
        policy_result = self.policy.evaluate(action, context)
        if self.working_memory is not None:
            self.working_memory.record_policy_decision(
                policy_result.action_type,
                policy_result.decision.value,
                policy_result.reason,
            )
        if policy_result.decision is PolicyDecision.CONFIRM:
            return ActionGatewayResult(
                False,
                "requires_confirmation",
                policy_result.reason,
                policy=policy_result,
            )
        if policy_result.decision is PolicyDecision.DENY:
            return ActionGatewayResult(
                False,
                "policy_denied",
                policy_result.reason,
                policy=policy_result,
            )

        try:
            validated = self.validator.validate(action)
        except ActionValidationError as exc:
            return ActionGatewayResult(
                False,
                "validation_failed",
                str(exc),
                policy=policy_result,
            )
        return ActionGatewayResult(
            True,
            "authorized",
            "Action passed JARVIS policy and validation; no action was executed.",
            action=validated,
            policy=policy_result,
        )


def execute_action(
    action: ComputerAction | dict[str, Any],
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compatibility helper returning a plain result dictionary."""
    outcome = ActionGateway().execute(action, context)
    return {
        "success": outcome.success,
        "status": outcome.status,
        "message": outcome.message,
        "action": outcome.action.action if outcome.action else None,
        "policy_decision": outcome.policy.decision.value if outcome.policy else None,
        "policy_rule": outcome.policy.policy_rule if outcome.policy else None,
        "result": outcome.result,
    }
