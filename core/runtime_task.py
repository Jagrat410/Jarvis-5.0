"""Authoritative in-process task lifecycle and active-executor control."""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from threading import RLock
from typing import Any, Callable


class TaskControlAction(str, Enum):
    PAUSE = "pause"
    RESUME = "resume"
    CANCEL = "cancel"
    STATUS = "status"


@dataclass(frozen=True)
class TaskControlRequest:
    action: TaskControlAction
    task_id: str | None = None
    reason: str | None = None


def parse_control_request(utterance: str, *, task_id: str | None = None) -> TaskControlRequest | None:
    if not isinstance(utterance, str):
        return None
    text = " ".join(utterance.strip().casefold().split())
    text = text.rstrip("?!")
    if not text:
        return None
    if text in {"pause", "pause task", "wait", "interrupt"}:
        return TaskControlRequest(TaskControlAction.PAUSE, task_id=task_id, reason="pause requested")
    if text in {"resume", "resume task", "continue", "continue task", "keep going"}:
        return TaskControlRequest(TaskControlAction.RESUME, task_id=task_id, reason="resume requested")
    if text in {"cancel", "cancel task", "stop", "abort", "stop task"}:
        return TaskControlRequest(TaskControlAction.CANCEL, task_id=task_id, reason="cancel requested")
    if text in {
        "status",
        "what are you doing",
        "what is the status",
        "what's the status",
        "what is the current task",
        "what are you working on",
        "where are you",
        "what step are you on",
        "show task status",
    }:
        return TaskControlRequest(TaskControlAction.STATUS, task_id=task_id, reason="status requested")
    return None


@dataclass
class RuntimeTaskContext:
    task_id: str
    goal: str
    mode: str
    state: str = "running"
    runtime_managed: bool = False
    executor: Any | None = None
    resume_callback: Callable[[], Any] | None = None
    created_at: str = ""
    plan_id: str | None = None
    current_step_id: int | None = None
    current_attempt_id: str | None = None
    current_resource_id: str | None = None

    def __post_init__(self) -> None:
        if not self.created_at:
            self.created_at = datetime.now(timezone.utc).isoformat()


class ActiveTaskController:
    """Route lifecycle signals to the executor for the active user task."""

    _TERMINAL_STATES = {"completed", "failed", "cancelled", "timed_out", "limit_reached"}
    _LIFECYCLE_STATES = {
        "created", "understanding", "waiting_for_clarification", "planning",
        "ready", "running", "observing", "verifying", "recovering",
        "replanning", "paused", "cancelling", "cancelled", "completed",
        "failed", "blocked", "timed_out", "limit_reached",
    }
    _ACTIVE_STATES = _LIFECYCLE_STATES - _TERMINAL_STATES

    def __init__(self) -> None:
        self._lock = RLock()
        self._active: RuntimeTaskContext | None = None

    def start_task(
        self,
        task_id: str,
        goal: str,
        mode: str,
        *,
        runtime_managed: bool = False,
    ) -> RuntimeTaskContext:
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string")
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("goal must be a non-empty string")
        with self._lock:
            if self._active is not None and self._active.state not in self._TERMINAL_STATES:
                if self._active.task_id != task_id:
                    raise RuntimeError("Another task is already active.")
                return self._active
            self._active = RuntimeTaskContext(
                task_id.strip(),
                goal.strip(),
                mode,
                state="running",
                runtime_managed=runtime_managed,
            )
            return self._active

    def is_runtime_task(self, task_id: str) -> bool:
        """Return whether an active task is owned by the runtime controller."""
        with self._lock:
            return bool(
                self._active is not None
                and self._active.task_id == task_id
                and self._active.runtime_managed
            )

    def get_active_task(self) -> RuntimeTaskContext | None:
        with self._lock:
            return self._active

    def attach_executor(
        self,
        task_id: str,
        executor: Any,
        *,
        resume_callback: Callable[[], Any] | None = None,
        plan_id: str | None = None,
    ) -> RuntimeTaskContext:
        with self._lock:
            context = self._require(task_id)
            context.executor = executor
            if resume_callback is not None:
                context.resume_callback = resume_callback
            context.plan_id = plan_id
            return context

    def set_active_step_identity(
        self,
        task_id: str,
        *,
        plan_id: str,
        step_id: int,
        attempt_id: str,
        resource_id: str | None = None,
    ) -> RuntimeTaskContext:
        if (
            not isinstance(plan_id, str) or not plan_id.strip()
            or isinstance(step_id, bool) or not isinstance(step_id, int)
            or step_id < 1
            or not isinstance(attempt_id, str) or not attempt_id.strip()
            or (resource_id is not None and (
                not isinstance(resource_id, str) or not resource_id.strip()
            ))
        ):
            raise ValueError("Active step identity is invalid.")
        with self._lock:
            context = self._require_active(task_id)
            if (
                not context.runtime_managed
                or context.plan_id != plan_id
                or context.state not in {"running", "processing"}
            ):
                raise RuntimeError("Active step does not match the runtime task.")
            context.current_step_id = step_id
            context.current_attempt_id = attempt_id
            context.current_resource_id = resource_id
            return context

    def bind_active_step_resource(
        self,
        task_id: str,
        *,
        plan_id: str,
        step_id: int,
        attempt_id: str,
        resource_id: str,
    ) -> RuntimeTaskContext:
        if not isinstance(resource_id, str) or not resource_id.strip():
            raise ValueError("Active step resource identity is invalid.")
        with self._lock:
            context = self._require_active(task_id)
            if (
                not context.runtime_managed
                or context.plan_id != plan_id
                or context.state not in {"running", "processing"}
                or context.current_step_id != step_id
                or context.current_attempt_id != attempt_id
                or context.current_resource_id not in (None, resource_id)
            ):
                raise RuntimeError("Active step resource does not match the runtime task.")
            context.current_resource_id = resource_id
            return context

    def pause_task(self, task_id: str | None = None) -> bool:
        with self._lock:
            context = self._require_active(task_id, allow_paused=True)
            executor = context.executor
        if executor is None:
            return False
        pause = getattr(executor, "pause", None)
        if pause is None:
            return False
        with self._lock:
            context = self._require_active(task_id, allow_paused=True)
            if context.state not in {"running", "processing", "paused", "cancelling"}:
                return False
            context.state = "paused"
        pause()
        return True

    def cancel_task(self, task_id: str | None = None) -> bool:
        with self._lock:
            context = self._require_active(task_id, allow_paused=True)
            executor = context.executor
            context.state = "cancelling"
        if executor is None:
            return False
        cancel = getattr(executor, "cancel", None)
        if cancel is None:
            return False
        cancel()
        # Cancellation is cooperative.  The worker owns terminalization
        # once it has observed the request and returned.
        return True

    def request_pause(self, task_id: str | None = None) -> bool:
        return self.pause_task(task_id)

    def request_cancel(self, task_id: str | None = None) -> bool:
        return self.cancel_task(task_id)

    def request_resume(self, task_id: str | None = None) -> Any:
        return self.resume_task(task_id)

    def request_cancellation(self, task_id: str | None = None) -> bool:
        """Mark cancellation as requested without pretending execution is async."""
        with self._lock:
            context = self._require_active(task_id, allow_paused=True)
            context.state = "cancelling"
            return True

    def resume_task(self, task_id: str | None = None) -> Any:
        with self._lock:
            context = self._require_active(task_id, allow_paused=True)
            if context.state != "paused":
                return False
            callback = context.resume_callback
            executor = context.executor
            resume = getattr(executor, "resume", None) if executor is not None else None
            if callback is None and not callable(resume):
                return False
            context.state = "running"
        if callback is not None:
            return callback()
        return resume()

    def get_status(self, task_id: str | None = None) -> RuntimeTaskContext | None:
        with self._lock:
            context = self._active
            if context is None:
                return None
            if task_id is not None and context.task_id != task_id:
                return None
            return context

    def finish_task(self, task_id: str, state: str) -> str:
        with self._lock:
            context = self._require(task_id)
            if state not in self._LIFECYCLE_STATES:
                raise ValueError("Invalid task lifecycle state.")
            if context.state in self._TERMINAL_STATES:
                raise RuntimeError("Task is already terminal.")
            if context.state == "cancelling" and state == "completed":
                state = "cancelled"
            context.state = state
            if state in self._TERMINAL_STATES:
                self._active = None
            return state

    def transition(self, task_id: str, state: str) -> RuntimeTaskContext:
        """Apply one auditable lifecycle state without creating another state owner."""
        with self._lock:
            context = self._require(task_id)
            if state not in self._LIFECYCLE_STATES:
                raise ValueError("Invalid task lifecycle state.")
            if context.state in self._TERMINAL_STATES:
                raise RuntimeError("Task is already terminal.")
            context.state = state
            if state in self._TERMINAL_STATES:
                self._active = None
            return context

    def clear_task(self, task_id: str) -> None:
        with self._lock:
            if self._active is not None and self._active.task_id == task_id:
                self._active = None

    def _require_active(self, task_id: str | None, *, allow_paused: bool = False) -> RuntimeTaskContext:
        context = self._active
        if context is None or (task_id is not None and context.task_id != task_id):
            raise RuntimeError("No matching active task.")
        allowed = {"running", "processing"}
        if allow_paused:
            allowed.add("paused")
        allowed.add("cancelling")
        allowed.add("waiting_for_clarification")
        if context.state not in allowed:
            raise RuntimeError("Task is not active.")
        return context

    def _require(self, task_id: str) -> RuntimeTaskContext:
        context = self._active
        if context is None or context.task_id != task_id:
            raise RuntimeError("No matching active task.")
        return context
