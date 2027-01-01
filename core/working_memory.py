"""Bounded, in-process working memory for the active JARVIS task."""

import os
import re
from collections.abc import Mapping
from copy import copy, deepcopy
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any
from uuid import uuid4

from core.durable_memory import DurableMemory
from core.privacy import scrub_sensitive_text, scrub_window_title
from core.security_guard import (
    SecurityError,
    validate_not_private,
    validate_parameter_paths,
)


class MemoryEventType(str, Enum):
    GOAL_STARTED = "goal_started"
    TASK_CREATED = "task_created"
    STEP_STARTED = "step_started"
    STEP_COMPLETED = "step_completed"
    STEP_FAILED = "step_failed"
    APPLICATION_CHANGED = "application_changed"
    OBSERVATION_UPDATED = "observation_updated"
    VERIFICATION_COMPLETED = "verification_completed"
    RECOVERY_STARTED = "recovery_started"
    RECOVERY_COMPLETED = "recovery_completed"
    CONFIRMATION_REQUIRED = "confirmation_required"
    CONFIRMATION_RESOLVED = "confirmation_resolved"
    TASK_CANCELLED = "task_cancelled"
    TASK_COMPLETED = "task_completed"
    TASK_FAILED = "task_failed"
    TASK_INTERRUPTED = "task_interrupted"
    TASK_RESUMED = "task_resumed"
    ACTION_RECORDED = "action_recorded"
    POLICY_EVALUATED = "policy_evaluated"
    PLAN_CREATED = "plan_created"
    REPLAN_STARTED = "replan_started"
    REPLAN_COMPLETED = "replan_completed"
    CONFIRMATION_RECEIVED = "confirmation_received"
    PAUSE_REQUESTED = "pause_requested"
    CHECKPOINT_CREATED = "checkpoint_created"
    PAUSE_REACHED_SAFE_BOUNDARY = "pause_reached_safe_boundary"
    RESUME_REQUESTED = "resume_requested"
    RESUME_REVALIDATED = "resume_revalidated"
    RESUME_STALE = "resume_stale"
    RESUME_REJECTED = "resume_rejected"
    RESUME_FAILED = "resume_failed"
    TASK_PAUSED = "task_paused"
    TASK_RESUME_REQUESTED = "task_resume_requested"
    RESUME_REVALIDATION_STARTED = "resume_revalidation_started"
    RESUME_REVALIDATION_PASSED = "resume_revalidation_passed"
    RESUME_REVALIDATION_FAILED = "resume_revalidation_failed"
    STALE_CHECKPOINT_DETECTED = "stale_checkpoint_detected"
    RESUME_REPLANNED = "resume_replanned"
    WORKSPACE_DETECTED = "workspace_detected"
    WORKSPACE_RESOLVED = "workspace_resolved"
    WORKSPACE_NOT_FOUND = "workspace_not_found"
    WORKSPACE_AMBIGUOUS = "workspace_ambiguous"
    WORKSPACE_CHANGED = "workspace_changed"
    WORKSPACE_VALIDATED = "workspace_validated"
    WORKSPACE_INVALIDATED = "workspace_invalidated"
    DEVELOPER_TASK_CREATED = "developer_task_created"
    PROJECT_INSPECTED = "project_inspected"
    DEVELOPMENT_APP_REQUESTED = "development_app_requested"
    DEVELOPMENT_APP_VERIFIED = "development_app_verified"
    DEVELOPMENT_APP_FAILED = "development_app_failed"
    DEVELOPER_TASK_COMPLETED = "developer_task_completed"
    DEVELOPER_TASK_FAILED = "developer_task_failed"


@dataclass(frozen=True)
class EnvironmentFingerprint:
    """Stable, non-sensitive identity of the observed execution environment."""

    active_application: str | None = None
    active_process: str | None = None
    active_window: str | None = None
    screen_width: int | None = None
    screen_height: int | None = None
    workspace_id: str | None = None
    project_id: str | None = None

    @classmethod
    def from_environment(cls, environment: "EnvironmentContext") -> "EnvironmentFingerprint":
        return cls(
            environment.active_application,
            environment.active_process,
            environment.active_window,
            environment.screen_width,
            environment.screen_height,
            environment.workspace_id,
            environment.project_id,
        )

    @property
    def value(self) -> str:
        import hashlib
        import json
        payload = {
            "application": self.active_application,
            "process": self.active_process,
            "window": self.active_window,
            "width": self.screen_width,
            "height": self.screen_height,
            "workspace": self.workspace_id,
            "project": self.project_id,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:24]

    @property
    def fingerprint(self) -> str:
        return self.value

    def matches(self, other: "EnvironmentFingerprint | None") -> bool:
        return other is not None and self.value == other.value


@dataclass(frozen=True)
class SafeCheckpoint:
    """Minimum safe state required to resume a paused task.

    Contains only non-sensitive execution metadata.  Never stores API keys,
    passwords, credentials, raw user speech, screenshots, clipboard contents,
    or unbounded model output.
    """

    checkpoint_id: str
    task_id: str
    goal: str
    plan_id: str | None
    current_step_id: int | None
    completed_step_ids: tuple[int, ...]
    pending_step_ids: tuple[int, ...]
    environment: EnvironmentFingerprint
    created_at: str
    reason: str
    task_status: str = "paused"
    failed_step_ids: tuple[int, ...] = ()
    retry_count: int = 0
    recovery_count: int = 0
    replan_count: int = 0
    last_action: str | None = None
    last_action_result: str | None = None
    observation_summary: str | None = None
    active_application: str | None = None
    resume_validity: str = "valid"
    workspace_id: str | None = None
    verified_step_ids: tuple[int, ...] = ()
    verified_evidence_ids: tuple[tuple[int, str], ...] = ()
    pending_repair: dict[str, Any] | None = None
    external_sessions: tuple[dict[str, Any], ...] = ()
    checkpoint_version: int = 1
    current_attempt_id: str | None = None
    resource_context_ids: tuple[str, ...] = ()

    @property
    def environment_fingerprint(self) -> str:
        return self.environment.value

    @property
    def is_resumable(self) -> bool:
        return self.resume_validity == "valid" and self.task_status in {"paused", "interrupted"}

    def to_dict(self) -> dict[str, Any]:
        return {
            "checkpoint_id": self.checkpoint_id,
            "task_id": self.task_id,
            "goal": self.goal,
            "plan_id": self.plan_id,
            "current_step_id": self.current_step_id,
            "completed_step_ids": list(self.completed_step_ids),
            "verified_step_ids": list(self.verified_step_ids),
            "verified_evidence_ids": {str(step): evidence for step, evidence in self.verified_evidence_ids},
            "pending_step_ids": list(self.pending_step_ids),
            "failed_step_ids": list(self.failed_step_ids),
            "environment_fingerprint": self.environment_fingerprint,
            "environment": self.environment.__dict__.copy(),
            "created_at": self.created_at,
            "reason": self.reason,
            "task_status": self.task_status,
            "retry_count": self.retry_count,
            "recovery_count": self.recovery_count,
            "replan_count": self.replan_count,
            "last_action": self.last_action,
            "last_action_result": self.last_action_result,
            "observation_summary": self.observation_summary,
            "active_application": self.active_application,
            "resume_validity": self.resume_validity,
            "workspace_id": self.workspace_id,
            "pending_repair": deepcopy(self.pending_repair) if self.pending_repair is not None else None,
            "external_sessions": deepcopy(list(self.external_sessions)),
            "checkpoint_version": self.checkpoint_version,
            "current_attempt_id": self.current_attempt_id,
            "resource_context_ids": list(self.resource_context_ids),
        }


@dataclass(frozen=True)
class ResumeRequest:
    task_id: str
    checkpoint_id: str
    goal: str
    environment: EnvironmentFingerprint


class ResumeStatus(str, Enum):
    ACCEPTED = "accepted"
    UNCHANGED = "unchanged"
    STALE = "stale"
    INVALID = "invalid"


@dataclass(frozen=True)
class ResumeResult:
    status: ResumeStatus
    request: ResumeRequest | None
    checkpoint: SafeCheckpoint | None = None
    message: str = ""

    @property
    def success(self) -> bool:
        return self.status in {ResumeStatus.ACCEPTED, ResumeStatus.UNCHANGED}


# Short aliases kept for integrations that refer to the v2 model names.
Checkpoint = SafeCheckpoint
EnvironmentFingerprintModel = EnvironmentFingerprint


@dataclass
class TaskContext:
    task_id: str | None = None
    task_state: str = "idle"
    current_step_id: int | None = None
    total_steps: int = 0
    completed_step_ids: list[int] = field(default_factory=list)
    verified_step_ids: list[int] = field(default_factory=list)
    pending_step_ids: list[int] = field(default_factory=list)
    failed_step_ids: list[int] = field(default_factory=list)
    retry_count: int = 0
    replan_count: int = 0
    current_step_description: str | None = None
    interruption_reason: str | None = None
    last_failure_reason: str | None = None
    plan_id: str | None = None
    current_plan: dict[str, Any] | None = None
    replan_context: dict[str, Any] | None = None
    workspace_id: str | None = None
    current_attempt_id: str | None = None
    current_capability: str | None = None
    current_action_id: str | None = None
    current_resource_id: str | None = None
    stall_count: int = 0
    evidence_metadata: dict[str, Any] = field(default_factory=dict)
    external_sessions: list[dict[str, Any]] = field(default_factory=list)

    @property
    def state(self) -> str:
        return self.task_state

    @property
    def current_plan_id(self) -> str | None:
        return self.plan_id


@dataclass
class EnvironmentContext:
    active_application: str | None = None
    active_process: str | None = None
    active_window: str | None = None
    screen_width: int | None = None
    screen_height: int | None = None
    observed_at: str | None = None
    workspace_id: str | None = None
    project_id: str | None = None


@dataclass(frozen=True)
class MemoryEvent:
    timestamp: str
    event_type: MemoryEventType
    task_id: str | None
    step_id: int | None
    application: str | None
    summary: str


@dataclass(frozen=True)
class WorkingMemorySnapshot:
    original_goal: str | None
    normalized_goal: str | None
    task: dict[str, Any]
    environment: dict[str, Any]
    last_action: str | None
    last_action_result: str | None
    last_verification_result: str | None
    last_failure_category: str | None
    recent_failures: tuple[dict[str, Any], ...]
    project_context: dict[str, str]
    pending_confirmation: dict[str, str] | None
    cancellation_requested: bool
    events: tuple[dict[str, Any], ...]
    completed_tasks: tuple[dict[str, Any], ...] = ()
    plan_id: str | None = None
    current_plan: dict[str, Any] | None = None
    replan_context: dict[str, Any] | None = None
    checkpoint: dict[str, Any] | None = None
    checkpoints: tuple[dict[str, Any], ...] = ()
    pause_requested: bool = False
    pending_repair: dict[str, Any] | None = None
    active_folder: str | None = None
    active_file: str | None = None
    active_repo: str | None = None
    recent_paths: tuple[dict[str, str], ...] = ()

    @property
    def task_context(self) -> dict[str, Any]:
        return self.task

    @property
    def current_plan_id(self) -> str | None:
        return self.plan_id

    @property
    def event_log(self) -> tuple[dict[str, Any], ...]:
        return self.events

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_goal": self.original_goal,
            "normalized_goal": self.normalized_goal,
            "task": deepcopy(self.task),
            "environment": deepcopy(self.environment),
            "last_action": self.last_action,
            "last_action_result": self.last_action_result,
            "last_verification_result": self.last_verification_result,
            "last_failure_category": self.last_failure_category,
            "recent_failures": deepcopy(list(self.recent_failures)),
            "project_context": deepcopy(self.project_context),
            "pending_confirmation": deepcopy(self.pending_confirmation),
            "cancellation_requested": self.cancellation_requested,
            "events": deepcopy(list(self.events)),
            "completed_tasks": deepcopy(list(self.completed_tasks)),
            "plan_id": self.plan_id,
            "current_plan_id": self.plan_id,
            "current_plan": deepcopy(self.current_plan),
            "replan_context": deepcopy(self.replan_context),
            "checkpoint": deepcopy(self.checkpoint),
            "checkpoints": deepcopy(list(self.checkpoints)),
            "pause_requested": self.pause_requested,
            "active_folder": self.active_folder,
            "active_file": self.active_file,
            "active_repo": self.active_repo,
            "recent_paths": deepcopy(list(self.recent_paths)),
        }


class WorkingMemory:
    CHECKPOINT_VERSION = 2
    MAX_CHECKPOINT_AGE_SECONDS = 24 * 60 * 60
    """Record active state without executing, persisting, or storing secrets."""

    MAX_EVENTS = 50
    MAX_COMPLETED_STEPS = 50
    MAX_TOTAL_STEPS = 50
    MAX_FAILURES = 20
    MAX_COMPLETED_TASKS = 10
    MAX_CONTEXT_ITEMS = 20
    MAX_CHECKPOINTS = 8
    MAX_RECENT_PATHS = 20

    def __init__(self, durable_memory: Any | None = None) -> None:
        # DurableMemory is optional for legacy callers, but the runtime lifecycle
        # now persists safe task metadata in the default application state store.
        try:
            self.durable_memory = durable_memory or DurableMemory()
        except (OSError, ValueError, TypeError):
            self.durable_memory = durable_memory
        self.original_goal: str | None = None
        self.normalized_goal: str | None = None
        self.task = TaskContext()
        self._observations: list[Any] = []
        self.environment = EnvironmentContext()
        self.last_action: str | None = None
        self.last_action_result: str | None = None
        self.last_verification_result: str | None = None
        self.last_failure_category: str | None = None
        self.recent_failures: list[dict[str, Any]] = []
        self.project_context: dict[str, str] = {}
        self.pending_confirmation: dict[str, str] | None = None
        self.cancellation_requested = False
        self.events: list[MemoryEvent] = []
        self.completed_tasks: list[dict[str, Any]] = []
        self.plan_id: str | None = None
        self.current_plan: dict[str, Any] | None = None
        self.replan_context: dict[str, Any] | None = None
        self.pending_repair: dict[str, Any] | None = None
        self.checkpoints: list[SafeCheckpoint] = []
        self.pause_requested = False
        self.active_folder: str | None = None
        self.active_file: str | None = None
        self.active_repo: str | None = None
        self.recent_paths: list[dict[str, str]] = []

    def _restore_checkpoints(self, checkpoint_entries: Any) -> list[SafeCheckpoint]:
        if not isinstance(checkpoint_entries, list):
            return []
        restored: list[SafeCheckpoint] = []
        for entry in checkpoint_entries[-self.MAX_CHECKPOINTS:]:
            if not isinstance(entry, dict):
                continue
            if not entry.get("checkpoint_id"):
                continue
            environment_payload = entry.get("environment") if isinstance(entry.get("environment"), dict) else {}
            env = EnvironmentFingerprint(
                active_application=self._safe_text(
                    environment_payload.get("active_application"), 120
                ),
                active_process=self._safe_text(
                    environment_payload.get("active_process"), 120
                ),
                active_window=scrub_window_title(
                    environment_payload.get("active_window"), 200
                ),
                screen_width=environment_payload.get("screen_width"),
                screen_height=environment_payload.get("screen_height"),
                workspace_id=environment_payload.get("workspace_id"),
                project_id=environment_payload.get("project_id"),
            )
            verified_pairs = entry.get("verified_evidence_ids", {})
            if isinstance(verified_pairs, dict):
                evidence = tuple((int(step), str(value)) for step, value in verified_pairs.items())
            else:
                evidence = ()
            restored.append(
                SafeCheckpoint(
                    checkpoint_id=str(entry["checkpoint_id"]),
                    task_id=str(entry.get("task_id") or self.task.task_id or ""),
                    goal=self._safe_text(str(entry.get("goal") or ""), 1000),
                    plan_id=self._safe_text(str(entry.get("plan_id") or ""), 160) if entry.get("plan_id") else None,
                    current_step_id=entry.get("current_step_id"),
                    completed_step_ids=tuple(int(step) for step in entry.get("completed_step_ids", [])),
                    pending_step_ids=tuple(int(step) for step in entry.get("pending_step_ids", [])),
                    environment=env,
                    created_at=str(entry.get("created_at") or self._now()),
                    reason=self._safe_text(str(entry.get("reason") or ""), 500),
                    task_status=str(entry.get("task_status") or "paused"),
                    failed_step_ids=tuple(int(step) for step in entry.get("failed_step_ids", [])),
                    retry_count=int(entry.get("retry_count") or 0),
                    recovery_count=int(entry.get("recovery_count") or 0),
                    replan_count=int(entry.get("replan_count") or 0),
                    last_action=self._safe_text(str(entry.get("last_action") or ""), 120) if entry.get("last_action") else None,
                    last_action_result=self._safe_text(str(entry.get("last_action_result") or ""), 500) if entry.get("last_action_result") else None,
                    observation_summary=self._safe_text(str(entry.get("observation_summary") or ""), 500) if entry.get("observation_summary") else None,
                    active_application=self._safe_text(str(entry.get("active_application") or ""), 120) if entry.get("active_application") else None,
                    resume_validity=str(entry.get("resume_validity") or "valid"),
                    workspace_id=self._safe_text(str(entry.get("workspace_id") or ""), 200) if entry.get("workspace_id") else None,
                    verified_step_ids=tuple(int(step) for step in entry.get("verified_step_ids", [])),
                    verified_evidence_ids=evidence,
                    pending_repair=deepcopy(entry.get("pending_repair")) if isinstance(entry.get("pending_repair"), dict) else None,
                    external_sessions=tuple(
                        dict(item) for item in entry.get("external_sessions", [])
                        if isinstance(item, dict)
                    )[:16],
                )
            )
        return restored

    def _restore_pending_repair(self, value: Any) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        required = ("task_id", "workspace_id", "plan_id", "pending_plan_id", "edit_id", "repair_round", "max_repair_rounds", "failure_evidence", "inspection_evidence")
        if any(not isinstance(value.get(key), str) or not value[key].strip() for key in required[:5]):
            return None
        if not isinstance(value.get("repair_round"), int) or not isinstance(value.get("max_repair_rounds"), int):
            return None
        if value["repair_round"] < 1 or value["max_repair_rounds"] < value["repair_round"]:
            return None
        if not isinstance(value.get("failure_evidence"), dict) or not isinstance(value.get("inspection_evidence"), dict):
            return None
        if not isinstance(value.get("proposal"), dict):
            return None
        proposal = value["proposal"]
        if any(
            not isinstance(proposal.get(key), str) or len(proposal[key]) > 200000
            for key in ("edit_id", "task_id", "plan_id", "workspace_id", "relative_path", "operation", "expected_content", "new_content", "description")
        ):
            return None
        bounded = deepcopy(value)
        bounded["task_id"] = self._safe_text(value["task_id"], 120)
        bounded["workspace_id"] = self._safe_text(value["workspace_id"], 200)
        bounded["plan_id"] = self._safe_text(value["plan_id"], 160)
        bounded["pending_plan_id"] = self._safe_text(value["pending_plan_id"], 160)
        bounded["edit_id"] = self._safe_text(value["edit_id"], 160)
        bounded["failure_evidence"] = {
            key: self._safe_text(item, 500) if isinstance(item, str) else item
            for key, item in value["failure_evidence"].items()
            if key in {"task_id", "plan_id", "step_id", "verification_state", "failure_code", "message", "affected_paths", "observed_at"}
        }
        bounded["inspection_evidence"] = {
            key: self._safe_text(item, 1000) if isinstance(item, str) else item
            for key, item in value["inspection_evidence"].items()
            if key in {"relative_path", "exact_content", "content_fingerprint", "observed_at"}
        }
        bounded["proposal"] = {
            key: self._safe_text(item, 200000) if isinstance(item, str) else item
            for key, item in proposal.items()
            if key in {
                "edit_id", "task_id", "plan_id", "workspace_id", "relative_path",
                "operation", "expected_content", "new_content", "description",
                "verification_requirements", "source", "provenance",
                "inspection_evidence", "created_at",
            }
        }
        return bounded

    def set_pending_repair(self, state: dict[str, Any]) -> None:
        validated = self._restore_pending_repair(state)
        if validated is None:
            raise ValueError("pending repair state is malformed")
        if self.task.task_id != validated["task_id"] or self.task.workspace_id != validated["workspace_id"]:
            raise ValueError("pending repair identity does not match active task")
        self.pending_repair = validated
        self.task.task_state = "repair_requires_confirmation"
        self._persist_durable()

    def clear_pending_repair(self) -> None:
        self.pending_repair = None
        self._persist_durable()

    def pending_repair_state(self) -> dict[str, Any] | None:
        return deepcopy(self.pending_repair) if self.pending_repair is not None else None

    def restore_from_durable(self, task_record: dict[str, Any] | None = None, *, task_id: str | None = None) -> bool:
        if self.durable_memory is None:
            return False
        if task_record is None:
            if task_id is not None:
                task_record = self.durable_memory.load_task(task_id)
            else:
                task_record = self.durable_memory.load_last_resumable_task()
        if not isinstance(task_record, dict):
            return False
        task_id = task_id or str(task_record.get("task_id") or "")
        if not task_id:
            return False
        self._reset_active_state()
        self.original_goal = self._safe_text(str(task_record.get("goal") or ""), 1000)
        self.normalized_goal = self._safe_text(str(task_record.get("normalized_goal") or ""), 1000) if task_record.get("normalized_goal") else None
        self.task.task_id = task_id
        self.task.task_state = str(task_record.get("status") or "paused")
        self.plan_id = self._safe_text(str(task_record.get("plan_id") or ""), 160) if task_record.get("plan_id") else None
        self.task.plan_id = self.plan_id
        self.task.workspace_id = self._safe_text(str(task_record.get("workspace_id") or ""), 200) if task_record.get("workspace_id") else None
        self.environment.workspace_id = self.task.workspace_id
        progress = task_record.get("progress", {}) if isinstance(task_record.get("progress"), dict) else {}
        self.task.current_step_id = progress.get("current_step_id")
        self.task.total_steps = int(progress.get("total_steps") or 0)
        self.task.retry_count = int(progress.get("retry_count") or 0)
        self.task.replan_count = int(progress.get("replan_count") or 0)
        self.task.completed_step_ids = [int(value) for value in task_record.get("executed_step_ids", [])]
        self.task.verified_step_ids = [int(value) for value in task_record.get("verified_step_ids", [])]
        self.task.pending_step_ids = [int(value) for value in task_record.get("pending_step_ids", [])]
        self.task.failed_step_ids = [int(value) for value in task_record.get("failed_step_ids", [])]
        self.recent_failures = list(task_record.get("failures", [])) if isinstance(task_record.get("failures"), list) else []
        self.recent_failures = self.recent_failures[-self.MAX_FAILURES:]
        checkpoints = task_record.get("checkpoints", [])
        self.checkpoints = self._restore_checkpoints(checkpoints)
        if self.checkpoints:
            latest = self.checkpoints[-1]
            self.task.current_step_id = latest.current_step_id
            self.task.workspace_id = self.task.workspace_id or latest.workspace_id
            self.environment.workspace_id = self.task.workspace_id
        self.task.current_plan = deepcopy(task_record.get("current_plan")) if isinstance(task_record.get("current_plan"), dict) else None
        self.pending_repair = self._restore_pending_repair(task_record.get("pending_repair"))
        self._record(MemoryEventType.TASK_RESUMED, summary="Task state restored from durable memory.")
        return True

    def _persist_durable(self, *, raise_errors: bool = False) -> bool:
        if self.durable_memory is None or not self.task.task_id:
            return True
        try:
            self.durable_memory.record_task({
                "task_id": self.task.task_id,
                "status": self.task.task_state,
                "goal": self.original_goal,
                "plan_id": self.plan_id,
                "workspace_id": self.task.workspace_id,
                "environment_fingerprint": self.environment_fingerprint.value,
                "executed_step_ids": list(self.task.completed_step_ids),
                "verified_step_ids": list(self.task.verified_step_ids),
                "pending_step_ids": list(self.task.pending_step_ids),
                "failed_step_ids": list(self.task.failed_step_ids),
                "progress": {
                    "current_step_id": self.task.current_step_id,
                    "total_steps": self.task.total_steps,
                    "retry_count": self.task.retry_count,
                    "replan_count": self.task.replan_count,
                },
                "checkpoints": [checkpoint.to_dict() for checkpoint in self.checkpoints[-self.MAX_CHECKPOINTS:]],
                "failures": list(self.recent_failures[-self.MAX_FAILURES:]),
                "clarification": None,
                "pending_repair": deepcopy(self.pending_repair) if self.pending_repair is not None else None,
            })
        except (OSError, TypeError, ValueError):
            # Persistence must never turn a running task into an unsafe retry.
            if raise_errors:
                raise
            return False
        return True

    @property
    def task_context(self) -> TaskContext:
        return self.task

    @property
    def current_plan_id(self) -> str | None:
        return self.plan_id

    @property
    def workspace_id(self) -> str | None:
        return self.task.workspace_id

    def set_workspace(self, workspace_id: str) -> None:
        """Attach a workspace identity to the active task."""
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise ValueError("workspace_id must be a non-empty string")
        self.task.workspace_id = self._safe_text(workspace_id.strip(), 200)
        self.environment.workspace_id = self.task.workspace_id
        self._record(MemoryEventType.WORKSPACE_DETECTED, summary=f"Workspace attached to task: {self.task.workspace_id}.")

    def record_workspace_event(self, event_type: MemoryEventType, summary: str) -> None:
        """Record a workspace-related event through the existing event architecture."""
        if event_type not in {
            MemoryEventType.WORKSPACE_DETECTED,
            MemoryEventType.WORKSPACE_RESOLVED,
            MemoryEventType.WORKSPACE_NOT_FOUND,
            MemoryEventType.WORKSPACE_AMBIGUOUS,
            MemoryEventType.WORKSPACE_CHANGED,
            MemoryEventType.WORKSPACE_VALIDATED,
            MemoryEventType.WORKSPACE_INVALIDATED,
            MemoryEventType.DEVELOPER_TASK_CREATED,
            MemoryEventType.PROJECT_INSPECTED,
            MemoryEventType.DEVELOPMENT_APP_REQUESTED,
            MemoryEventType.DEVELOPMENT_APP_VERIFIED,
            MemoryEventType.DEVELOPMENT_APP_FAILED,
            MemoryEventType.DEVELOPER_TASK_COMPLETED,
            MemoryEventType.DEVELOPER_TASK_FAILED,
        }:
            raise ValueError(f"Not a workspace event type: {event_type}")
        self._record(event_type, summary=self._safe_text(summary, 500) or "Workspace event.")

    def start_goal(
        self,
        goal: str,
        *,
        normalized_goal: str | None = None,
        task_id: str | None = None,
        resume: bool = False,
    ) -> str:
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("goal must be a non-empty string")
        if resume and self.can_resume(goal=goal, task_id=task_id):
            self.resume_task()
            return self.task.task_id or ""
        self._reset_active_state()
        self.original_goal = self._safe_text(goal.strip(), 1000)
        self.normalized_goal = self._safe_text(normalized_goal.strip(), 1000) if isinstance(normalized_goal, str) and normalized_goal.strip() else None
        self.task.task_id = task_id or uuid4().hex
        self._runtime_managed = task_id is not None
        self._record(MemoryEventType.GOAL_STARTED, summary="Goal started.")
        self._persist_durable()
        return self.task.task_id

    def bind_runtime_task(self, task_id: str) -> None:
        """Bind memory to the authoritative runtime identity."""
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string")
        self._runtime_managed = True
        self.task.task_id = task_id.strip()

    @property
    def runtime_managed(self) -> bool:
        return bool(getattr(self, "_runtime_managed", False))

    def create_task(self, task_id: str, total_steps: int, *, state: str = "pending") -> None:
        if (
            not isinstance(task_id, str) or not task_id.strip()
            or isinstance(total_steps, bool)
            or not isinstance(total_steps, int)
            or total_steps < 1 or total_steps > self.MAX_TOTAL_STEPS
        ):
            raise ValueError("task_id and positive total_steps are required")
        self.task.task_id = task_id[:120]
        self.task.total_steps = total_steps
        self.task.pending_step_ids = list(range(1, total_steps + 1))
        self.task.task_state = state[:60]
        self._record(MemoryEventType.TASK_CREATED, summary="Task created.")

    def record_plan(
        self,
        goal: str,
        total_steps: int,
        *,
        plan_id: str | None = None,
        plan: dict[str, Any] | None = None,
    ) -> None:
        """Retain only safe planning metadata before execution begins."""
        if (
            not isinstance(goal, str) or not goal.strip()
            or isinstance(total_steps, bool)
            or not isinstance(total_steps, int)
            or total_steps < 1 or total_steps > self.MAX_TOTAL_STEPS
        ):
            raise ValueError("goal and positive total_steps are required")
        self.original_goal = self._safe_text(goal.strip(), 1000)
        self.task.total_steps = total_steps
        self.plan_id = self._safe_text(plan_id, 160)
        self.task.plan_id = self.plan_id
        self.current_plan = self._safe_plan(plan)
        self.task.current_plan = deepcopy(self.current_plan)
        self._record(MemoryEventType.PLAN_CREATED, summary=f"Validated plan with {total_steps} step(s).")
        self._persist_durable()

    def set_plan(
        self,
        plan_id: str,
        plan: dict[str, Any],
        *,
        total_steps: int | None = None,
    ) -> None:
        """Retain bounded, non-sensitive identity/shape for the active plan."""
        if not isinstance(plan_id, str) or not plan_id.strip():
            raise ValueError("plan_id must be a non-empty string")
        if not isinstance(plan, dict):
            raise TypeError("plan must be a mapping")
        if total_steps is not None:
            if not isinstance(total_steps, int) or total_steps < 1:
                raise ValueError("total_steps must be positive")
            self.task.total_steps = total_steps
        self.plan_id = self._safe_text(plan_id.strip(), 160)
        self.task.plan_id = self.plan_id
        self.current_plan = self._safe_plan(plan)
        self.task.current_plan = deepcopy(self.current_plan)
        self._record(MemoryEventType.PLAN_CREATED, summary=f"Plan {self.plan_id} is active.")

    def set_replan_context(self, context: dict[str, Any] | None) -> None:
        """Store only bounded diagnostic context for the latest replan."""
        self.replan_context = self._safe_context(context)
        self.task.replan_context = deepcopy(self.replan_context)

    def start_step(self, step_id: int, description: str, application: str | None = None) -> None:
        self.task.current_step_id = step_id
        self.task.current_step_description = self._safe_text(description, 500)
        self.task.task_state = "running"
        self.last_failure_category = None
        self._record(MemoryEventType.STEP_STARTED, step_id=step_id, application=self._safe_text(application, 120), summary="Step started.")

    def set_attempt_context(
        self, attempt_id: str, *, capability: str | None = None,
        resource_id: str | None = None,
    ) -> None:
        self.task.current_attempt_id = self._safe_text(attempt_id, 160)
        self.task.current_capability = self._safe_text(capability, 120) or None
        self.task.current_action_id = None
        self.task.current_resource_id = self._safe_text(resource_id, 160) or None

    def progress_snapshot(self) -> dict[str, Any]:
        """Return bounded progress derived from the authoritative task context."""
        verified = set(self.task.verified_step_ids)
        completed = set(self.task.completed_step_ids)
        failed = set(self.task.failed_step_ids)
        pending = set(self.task.pending_step_ids) - verified - failed
        return {
            "task_id": self.task.task_id,
            "plan_id": self.task.plan_id,
            "state": self.task.task_state,
            "current_step_id": self.task.current_step_id,
            "current_attempt_id": self.task.current_attempt_id,
            "current_capability": self.task.current_capability,
            "current_resource_id": self.task.current_resource_id,
            "completed_step_ids": sorted(completed),
            "verified_step_ids": sorted(verified),
            "pending_step_ids": sorted(pending),
            "failed_step_ids": sorted(failed),
            "retry_count": self.task.retry_count,
            "replan_count": self.task.replan_count,
            "checkpoint_id": self.checkpoint.checkpoint_id if self.checkpoint else None,
        }

    def detect_stall(self, previous: Mapping[str, Any] | None, *, max_repeats: int = 2) -> bool:
        """Detect repeated bounded progress snapshots without taking side effects."""
        current = self.progress_snapshot()
        if previous is None:
            self.task.stall_count = 0
            return False
        comparable = (
            current["state"], current["current_step_id"], current["current_attempt_id"],
            tuple(current["verified_step_ids"]), tuple(current["failed_step_ids"]),
            current["retry_count"], current["replan_count"],
        )
        prior = (
            previous.get("state"), previous.get("current_step_id"), previous.get("current_attempt_id"),
            tuple(previous.get("verified_step_ids", ())), tuple(previous.get("failed_step_ids", ())),
            previous.get("retry_count", 0), previous.get("replan_count", 0),
        )
        self.task.stall_count = self.task.stall_count + 1 if comparable == prior else 0
        return self.task.stall_count >= max(1, max_repeats)

    def mark_running(self) -> None:
        """Mark the active checkpoint as running without changing its identity."""
        if self.task.task_id is not None:
            self.task.task_state = "running"

    @property
    def environment_fingerprint(self) -> EnvironmentFingerprint:
        return EnvironmentFingerprint.from_environment(self.environment)

    @property
    def checkpoint(self) -> SafeCheckpoint | None:
        return self.checkpoints[-1] if self.checkpoints else None

    @property
    def checkpoint_history(self) -> tuple[SafeCheckpoint, ...]:
        return tuple(self.checkpoints)

    def request_pause(self, reason: str = "Pause requested by the user.") -> bool:
        """Request a pause; execution stops only at its next safe boundary."""
        if self.task.task_id is None or self.task.task_state in {"completed", "cancelled"}:
            return False
        self.pause_requested = True
        self._record(MemoryEventType.PAUSE_REQUESTED, summary=self._safe_text(reason, 500) or "Pause requested.")
        return True

    def pause_at_safe_boundary(self, reason: str = "Task paused at a safe boundary.") -> SafeCheckpoint | None:
        """Materialize a checkpoint after the current action has finished."""
        if self.task.task_id is None:
            return None
        self.pause_requested = False
        self.cancellation_requested = False
        self.task.task_state = "paused"
        self.task.interruption_reason = self._safe_text(reason, 500)
        checkpoint = SafeCheckpoint(
            checkpoint_id=f"checkpoint-{uuid4().hex}",
            task_id=self.task.task_id,
            goal=self._safe_text(self.original_goal, 1000) or "",
            plan_id=self.plan_id,
            current_step_id=self.task.current_step_id,
            completed_step_ids=tuple(self.task.completed_step_ids[-self.MAX_COMPLETED_STEPS:]),
            verified_step_ids=tuple(self.task.verified_step_ids[-self.MAX_COMPLETED_STEPS:]),
            verified_evidence_ids=tuple(
                (step_id, str(self.task.evidence_metadata.get(str(step_id), {}).get("evidence_id", "")))
                for step_id in self.task.verified_step_ids[-self.MAX_COMPLETED_STEPS:]
                if self.task.evidence_metadata.get(str(step_id), {}).get("evidence_id")
            ),
            pending_step_ids=tuple(self.task.pending_step_ids[-self.MAX_COMPLETED_STEPS:]),
            environment=self.environment_fingerprint,
            created_at=self._now(),
            reason=self.task.interruption_reason or "Task paused.",
            task_status="paused",
            failed_step_ids=tuple(self.task.failed_step_ids[-self.MAX_COMPLETED_STEPS:]),
            retry_count=self.task.retry_count,
            recovery_count=self.task.retry_count,
            replan_count=self.task.replan_count,
            last_action=self.last_action,
            last_action_result=self.last_action_result,
            observation_summary=self.last_verification_result,
            active_application=self.environment.active_application,
            resume_validity="valid",
            workspace_id=self.task.workspace_id,
            pending_repair=deepcopy(self.pending_repair) if self.pending_repair is not None else None,
            external_sessions=tuple(deepcopy(self.task.external_sessions[-16:])),
            checkpoint_version=self.CHECKPOINT_VERSION,
            current_attempt_id=self.task.current_attempt_id,
            resource_context_ids=tuple(
                item.get("session_id", "") for item in self.task.external_sessions
                if item.get("session_id")
            ),
        )
        self.checkpoints.append(checkpoint)
        self.checkpoints[:] = self.checkpoints[-self.MAX_CHECKPOINTS:]
        if self.durable_memory is not None and self.task.task_id:
            try:
                self.durable_memory.save_checkpoint(self.task.task_id, checkpoint.to_dict())
            except (OSError, TypeError, ValueError):
                pass
        self._record(MemoryEventType.CHECKPOINT_CREATED, summary="Safe checkpoint created.")
        self._record(MemoryEventType.PAUSE_REACHED_SAFE_BOUNDARY, summary="Task paused at a safe boundary.")
        self._record(MemoryEventType.TASK_PAUSED, summary="Task paused; checkpoint preserved for resume.")
        self._persist_durable()
        return checkpoint

    def complete_step(self, step_id: int, application: str | None = None) -> None:
        if step_id not in self.task.completed_step_ids:
            self.task.completed_step_ids.append(step_id)
            self.task.completed_step_ids[:] = self.task.completed_step_ids[-self.MAX_COMPLETED_STEPS:]
        if step_id in self.task.pending_step_ids:
            self.task.pending_step_ids.remove(step_id)
        if step_id in self.task.failed_step_ids:
            self.task.failed_step_ids.remove(step_id)
        self.task.task_state = "running"
        self.last_action_result = "completed"
        self._record(MemoryEventType.STEP_COMPLETED, step_id=step_id, application=self._safe_text(application, 120), summary="Step completed.")

    def set_external_session_metadata(self, entries: Any) -> None:
        """Persist bounded external-session identity metadata for checkpoints."""
        if not isinstance(entries, (list, tuple)):
            return
        bounded: list[dict[str, Any]] = []
        for entry in entries[:16]:
            if not isinstance(entry, dict):
                continue
            bounded.append({
                "task_id": self._safe_text(str(entry.get("task_id") or ""), 120),
                "session_id": self._safe_text(str(entry.get("session_id") or ""), 120),
                "tool_type": self._safe_text(str(entry.get("tool_type") or ""), 40),
                "workspace_id": self._safe_text(str(entry.get("workspace_id") or ""), 120) or None,
                "state": self._safe_text(str(entry.get("state") or ""), 40),
                "last_evidence_identity": self._safe_text(str(entry.get("last_evidence_identity") or ""), 80) or None,
                "cancellation_requested": bool(entry.get("cancellation_requested", False)),
                "stale_reason": self._safe_text(str(entry.get("stale_reason") or ""), 200) or None,
            })
        self.task.external_sessions = bounded
        self._persist_durable()

    def fail_step(self, step_id: int, category: str, summary: str, application: str | None = None) -> None:
        if step_id not in self.task.failed_step_ids:
            self.task.failed_step_ids.append(step_id)
            self.task.failed_step_ids[:] = self.task.failed_step_ids[-self.MAX_COMPLETED_STEPS:]
        if step_id in self.task.pending_step_ids:
            self.task.pending_step_ids.remove(step_id)
        self.task.task_state = "failed"
        self.last_failure_category = self._safe_text(category, 120)
        self.recent_failures.append({
            "timestamp": self._now(),
            "task_id": self.task.task_id,
            "step_id": step_id,
            "application": self._safe_text(application, 120),
            "category": self._safe_text(category, 120),
            "summary": self._safe_text(summary, 500),
        })
        self.recent_failures[:] = self.recent_failures[-self.MAX_FAILURES:]
        self._record(MemoryEventType.STEP_FAILED, step_id=step_id, application=self._safe_text(application, 120), summary=self._safe_text(summary, 500))
        self._persist_durable()

    def record_retry(self, summary: str = "Step retry requested.") -> None:
        self.task.retry_count += 1
        self._record(MemoryEventType.RECOVERY_STARTED, summary=self._safe_text(summary, 500))

    def record_replan(
        self,
        started: bool,
        summary: str = "Replan transition recorded.",
        *,
        plan_id: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        if started:
            self.task.replan_count += 1
            event_type = MemoryEventType.REPLAN_STARTED
        else:
            event_type = MemoryEventType.REPLAN_COMPLETED
        if plan_id is not None:
            self.plan_id = self._safe_text(plan_id, 160)
            self.task.plan_id = self.plan_id
        if context is not None:
            self.set_replan_context(context)
        self._record(event_type, summary=self._safe_text(summary, 500))

    def preserve_verified_steps(self, valid_step_ids: set[int]) -> None:
        """Retain only evidence whose step identity remains valid in a replan."""
        self.task.verified_step_ids[:] = [
            step_id for step_id in self.task.verified_step_ids if step_id in valid_step_ids
        ]
        self.task.completed_step_ids[:] = [
            step_id for step_id in self.task.completed_step_ids if step_id in valid_step_ids
        ]
        self.task.evidence_metadata = {
            key: value for key, value in self.task.evidence_metadata.items()
            if key.isdigit() and int(key) in valid_step_ids
        }
        self._persist_durable()

    def update_observation(self, observation: Any) -> None:
        if (
            isinstance(getattr(observation, "observation_id", None), str)
            and getattr(observation, "observation_id", "").strip()
            and getattr(observation, "step_id", None) is not None
        ):
            self.record_observation(observation)
        process_name = getattr(observation, "active_application", None)
        window_title = getattr(observation, "active_window_title", None)
        self.environment.active_process = self._safe_text(process_name, 120)
        self.environment.active_application = self._safe_text(process_name, 120)
        self.environment.active_window = scrub_window_title(window_title, 200)
        self.environment.screen_width = getattr(observation, "screen_width", None)
        self.environment.screen_height = getattr(observation, "screen_height", None)
        self.environment.observed_at = self._safe_text(getattr(observation, "timestamp", None), 80)
        self._record(MemoryEventType.OBSERVATION_UPDATED, application=self.environment.active_application, summary="Screen observation updated.")

    def record_observation(self, observation: Any) -> None:
        """Retain a bounded observation history for exact or latest step lookup."""
        observation_id = getattr(observation, "observation_id", None)
        if not isinstance(observation_id, str) or not observation_id.strip():
            return
        safe_observation = self._sanitize_observation(observation)
        self._observations = [
            item for item in self._observations
            if getattr(item, "observation_id", None) != observation_id
        ]
        if safe_observation is not None:
            self._observations.append(safe_observation)
        del self._observations[:-100]
        step_id = getattr(observation, "step_id", None)
        if step_id is None:
            return
        step_key = str(step_id)
        previous = self.task.evidence_metadata.get(step_key)
        if not isinstance(previous, Mapping):
            return
        current_identity = {
            "task_id": getattr(observation, "task_id", None),
            "application": getattr(observation, "application", None),
            "hwnd": getattr(observation, "window_handle", None),
            "active_process_id": getattr(observation, "active_process_id", None),
        }
        unchanged = self._delivery_identity_unchanged(
            previous, current_identity,
        )
        for key in ("delivery_confirmed", "text_typed_observed"):
            received = getattr(observation, key, False) is True
            if unchanged and self.task.evidence_metadata[step_key].get(key) is True:
                continue
            self.task.evidence_metadata[step_key][key] = received

    @classmethod
    def _sanitize_observation(cls, observation: Any) -> Any | None:
        if is_dataclass(observation):
            available_fields = {item.name for item in fields(observation)}
        else:
            try:
                available_fields = set(vars(observation))
            except TypeError:
                return None
        changes: dict[str, Any] = {}
        for field_name in ("active_window_title", "active_window"):
            if field_name in available_fields:
                safe_value = scrub_window_title(
                    getattr(observation, field_name), 200
                )
                if safe_value != getattr(observation, field_name):
                    changes[field_name] = safe_value
        for field_name in ("active_application", "application", "active_process"):
            if field_name in available_fields:
                safe_value = cls._safe_text(
                    getattr(observation, field_name), 120
                )
                if safe_value != getattr(observation, field_name):
                    changes[field_name] = safe_value
        for field_name in ("visible_text", "uia_text_state", "error"):
            if field_name in available_fields:
                safe_value = cls._safe_text(
                    getattr(observation, field_name), 4000
                )
                if safe_value != getattr(observation, field_name):
                    changes[field_name] = safe_value
        if (
            "screenshot_path" in available_fields
            and getattr(observation, "screenshot_path") is not None
        ):
            changes["screenshot_path"] = None
        if not changes:
            return observation
        if is_dataclass(observation):
            try:
                return replace(observation, **changes)
            except (TypeError, ValueError):
                return None
        try:
            safe_observation = copy(observation)
            for field_name, value in changes.items():
                setattr(safe_observation, field_name, value)
            return safe_observation
        except (AttributeError, TypeError, ValueError):
            return None

    @staticmethod
    def _delivery_identity_unchanged(
        previous: Mapping[str, Any],
        current: Mapping[str, Any],
    ) -> bool:
        for key in ("task_id", "application"):
            old_value = previous.get(key)
            new_value = current.get(key)
            if (
                old_value is not None
                and new_value is not None
                and old_value != new_value
            ):
                return False
        previous_pid = previous.get("active_process_id")
        current_pid = current.get("active_process_id")
        previous_pid_valid = (
            isinstance(previous_pid, int)
            and not isinstance(previous_pid, bool)
            and previous_pid > 0
        )
        current_pid_valid = (
            isinstance(current_pid, int)
            and not isinstance(current_pid, bool)
            and current_pid > 0
        )
        if previous_pid_valid and current_pid_valid:
            return previous_pid == current_pid
        for key in ("hwnd", "active_process_id"):
            old_value = previous.get(key)
            new_value = current.get(key)
            if (
                old_value is not None
                and new_value is not None
                and old_value != new_value
            ):
                return False
        return True

    def get_observation_for_step(
        self,
        step_id: int,
        *,
        task_id: str | None = None,
        attempt_id: str | None = None,
        plan_id: str | None = None,
    ) -> Any | None:
        """Find the exact attempt observation, falling back to latest task-step evidence."""
        candidates = [
            item for item in self._observations
            if getattr(item, "step_id", None) == step_id
            and (
                task_id is None
                or getattr(item, "task_id", None) == task_id
            )
        ]
        if attempt_id is not None:
            exact = [
                item for item in candidates
                if getattr(item, "attempt_id", None) == attempt_id
                and (
                    plan_id is None
                    or getattr(item, "plan_id", None) == plan_id
                )
            ]
            if exact:
                return exact[-1]
        if plan_id is not None:
            same_plan = [
                item for item in candidates
                if getattr(item, "plan_id", None) == plan_id
            ]
            if same_plan:
                candidates = same_plan
        return candidates[-1] if candidates else None

    def record_application_change(self, application: str, summary: str = "Application transition recorded.") -> None:
        self.environment.active_application = self._safe_text(application, 120)
        self._record(MemoryEventType.APPLICATION_CHANGED, application=self.environment.active_application, summary=self._safe_text(summary, 500))

    def record_action(self, action: str, result: str) -> None:
        self.last_action = self._safe_text(action, 120)
        self.last_action_result = self._safe_text(result, 500)
        if self.task.current_attempt_id:
            self.task.current_action_id = self.last_action
        self._record(
            MemoryEventType.ACTION_RECORDED,
            application=self.environment.active_application,
            summary=f"{self.last_action}: {self.last_action_result}",
        )

    def record_resolved_path(
        self,
        path: str | os.PathLike[str],
        kind: str,
        label: str | None = None,
    ) -> str | None:
        """Normalize and remember one verified filesystem or repository path."""
        if kind not in {"folder", "file", "repo"}:
            raise ValueError("path kind must be folder, file, or repo")
        try:
            raw = Path(path).expanduser()
            normalized = validate_not_private(raw)
            if not normalized.is_absolute():
                normalized = normalized.resolve(strict=False)
            else:
                normalized = normalized.resolve(strict=False)
            validate_parameter_paths({"path": str(normalized)})
        except (SecurityError, OSError, ValueError, TypeError):
            return None
        normalized_text = os.path.normpath(str(normalized))
        timestamp = self._now()
        clean_label = self._safe_text(label or normalized.name or kind, 120)
        entry = {
            "path": normalized_text,
            "kind": kind,
            "label": clean_label,
            "timestamp": timestamp,
        }
        self.recent_paths = [
            item for item in self.recent_paths
            if os.path.normcase(item.get("path", "")) != os.path.normcase(normalized_text)
        ]
        self.recent_paths.append(entry)
        self.recent_paths = self.recent_paths[-self.MAX_RECENT_PATHS:]
        if kind == "folder":
            self.active_folder = normalized_text
        elif kind == "file":
            self.active_file = normalized_text
        else:
            self.active_repo = normalized_text
        self._record(
            MemoryEventType.ACTION_RECORDED,
            application=self.environment.active_application,
            summary=f"Resolved {kind}: {normalized_text}",
        )
        return normalized_text

    def resolve_reference(self, query: str) -> str | None:
        """Resolve anaphoric references and case-insensitive names against known paths."""
        if not isinstance(query, str):
            return None
        text = " ".join(query.strip().lower().replace("\\", " ").replace("/", " ").split())
        if text in {
            "that folder", "this folder", "the folder", "folder",
            "that directory", "this directory", "the directory",
        }:
            return self.active_folder
        if text in {"that file", "this file", "the file", "file"}:
            return self.active_file
        if text in {"that repo", "this repo", "the repo", "repo", "repository"}:
            return self.active_repo
        if text in {"it", "that", "this"}:
            if self.active_file:
                return self.active_file
            if self.active_folder:
                return self.active_folder
            return self.active_repo

        candidates = []
        if self.active_folder:
            candidates.append(self.active_folder)
        if self.active_file:
            candidates.append(self.active_file)
        if self.active_repo:
            candidates.append(self.active_repo)
        candidates.extend(item.get("path", "") for item in reversed(self.recent_paths))

        needle = text.strip()
        for candidate in candidates:
            if not candidate:
                continue
            try:
                name = Path(candidate).name.casefold()
            except (OSError, ValueError):
                continue
            label_matches = any(
                item.get("path") == candidate
                and str(item.get("label", "")).casefold() == needle
                for item in reversed(self.recent_paths)
            )
            if name == needle or label_matches:
                return candidate
        return None

    def record_policy_decision(self, action: str, decision: str, reason: str = "") -> None:
        """Record a non-sensitive policy outcome for status and diagnostics."""
        self._record(
            MemoryEventType.POLICY_EVALUATED,
            summary=self._safe_text(f"{action}: {decision}. {reason}", 500),
        )

    def record_verification(
        self,
        success: bool,
        summary: str,
        *,
        step_id: int | None = None,
        evidence_id: str | None = None,
    ) -> None:
        self.last_verification_result = "passed" if success else "failed"
        if success and step_id is not None and step_id not in self.task.verified_step_ids:
            self.task.verified_step_ids.append(step_id)
            self.task.verified_step_ids[:] = self.task.verified_step_ids[-self.MAX_COMPLETED_STEPS:]
            self.task.evidence_metadata.setdefault(str(step_id), {}).update({
                "evidence_id": self._safe_text(evidence_id, 160),
                "verified": True,
            })
        self._record(MemoryEventType.VERIFICATION_COMPLETED, application=self.environment.active_application, summary=self._safe_text(summary, 500))

    def record_evidence_metadata(self, observation: Any, verification: Any) -> None:
        """Store only bounded provenance/status metadata, never raw evidence."""
        metadata = {
            "task_id": getattr(observation, "task_id", None),
            "plan_id": getattr(observation, "plan_id", None),
            "step_id": getattr(observation, "step_id", None),
            "capability_id": getattr(observation, "capability_id", None),
            "observation_status": getattr(
                getattr(observation, "status", "unknown"),
                "value",
                getattr(observation, "status", "unknown"),
            ),
            "freshness": getattr(getattr(observation, "freshness", None), "value",
                                 getattr(observation, "freshness", None)),
            "verification_status": getattr(verification, "status", "unknown"),
            "verified": getattr(verification, "passed", None),
            "evidence_id": getattr(observation, "evidence_id", None),
            "observation_id": getattr(observation, "observation_id", None),
            "observed_at": getattr(observation, "observed_at", None),
            "attempt_id": getattr(observation, "attempt_id", None),
        }
        for key in (
            "text_typed_observed", "delivery_confirmed",
        ):
            value = getattr(observation, key, None)
            if isinstance(value, bool):
                metadata[key] = value
        evidence = getattr(observation, "data", {})
        if isinstance(evidence, Mapping):
            screen_status = evidence.get("observation_status")
            if screen_status in {"ok", "degraded"}:
                metadata["observation_status"] = screen_status
            evidence_freshness = evidence.get("freshness")
            if evidence_freshness is not None:
                metadata["freshness"] = evidence_freshness
            for key in ("observation_id", "evidence_id", "observed_at"):
                value = evidence.get(key)
                if value is not None:
                    metadata[key] = value
            metadata.update({
                key: evidence[key]
                for key in (
                    "action_gateway_status", "execution_policy_decision",
                    "browser_failure_code", "resource_id", "browser_context_owned",
                    "application", "application_identity_observed", "hwnd",
                    "active_process_id",
                )
                if key in evidence
            })
            for key in (
                "visible_text_available", "visible_text_observed",
                "window_text_available", "window_text_observed",
                "expected_text_visible", "text_delivery_confirmed",
                "input_delivery_confirmed", "action_delivered",
                "text_typed_observed", "delivery_confirmed",
            ):
                if isinstance(evidence.get(key), bool):
                    if key in {"text_typed_observed", "delivery_confirmed"}:
                        metadata[key] = (
                            metadata.get(key) is True
                            or evidence[key] is True
                        )
                    else:
                        metadata[key] = evidence[key]
            action_result = evidence.get("action_result")
            if isinstance(action_result, Mapping):
                for key in (
                    "text_typed_observed", "delivery_confirmed",
                    "input_delivery_confirmed",
                ):
                    if isinstance(action_result.get(key), bool):
                        metadata[key] = (
                            metadata.get(key) is True
                            or action_result[key] is True
                        )
        verification_evidence = getattr(verification, "evidence", {})
        if isinstance(verification_evidence, Mapping):
            for key in (
                "expected_text_visible", "text_delivery_confirmed",
                "input_delivery_confirmed", "action_delivered",
                "text_typed_observed", "delivery_confirmed",
            ):
                if isinstance(verification_evidence.get(key), bool):
                    metadata[key] = (
                        metadata.get(key) is True
                        or verification_evidence[key] is True
                    )
            diagnostics = verification_evidence.get("verification_diagnostics")
            if isinstance(diagnostics, Mapping):
                metadata["verification_diagnostics"] = {
                    key: diagnostics[key]
                    for key in (
                        "host_match", "destination_match", "title_match", "content_match",
                        "freshness_valid", "identity_valid",
                        "observation_valid",
                        "execution_policy_ownership_valid",
                        "browser_failure_code",
                    )
                    if key in diagnostics
                }
        metadata = {
            key: self._safe_text(value, 120) if isinstance(value, str) else value
            for key, value in metadata.items()
            if value is not None
        }
        step_key = str(metadata.get("step_id")) if metadata.get("step_id") is not None else None
        if step_key is not None:
            screen_observation = self.get_observation_for_step(
                metadata["step_id"],
                task_id=metadata.get("task_id"),
                attempt_id=metadata.get("attempt_id"),
                plan_id=metadata.get("plan_id"),
            )
            if screen_observation is not None:
                screen_id = getattr(screen_observation, "observation_id", None)
                screen_observed_at = (
                    getattr(screen_observation, "observed_at", None)
                    or getattr(screen_observation, "timestamp", None)
                )
                if (
                    isinstance(screen_id, str)
                    and screen_id.strip()
                    and isinstance(screen_observed_at, str)
                    and screen_observed_at.strip()
                ):
                    metadata.update({
                        "observation_id": screen_id,
                        "evidence_id": screen_id,
                        "observed_at": screen_observed_at,
                        "observation_status": getattr(
                            screen_observation, "observation_status",
                            metadata.get("observation_status"),
                        ),
                        "freshness": getattr(
                            screen_observation, "freshness",
                            metadata.get("freshness"),
                        ),
                    })
                    for source, target in (
                        ("application", "application"),
                        ("application_identity_observed", "application_identity_observed"),
                        ("window_handle", "hwnd"),
                        ("active_process_id", "active_process_id"),
                    ):
                        value = getattr(screen_observation, source, None)
                        if value is not None:
                            metadata[target] = value
                    for source, target in (
                        ("visible_text", "visible_text_available"),
                        ("window_text", "window_text_available"),
                        ("uia_text_state", "window_text_available"),
                    ):
                        value = getattr(screen_observation, source, None)
                        if isinstance(value, str):
                            metadata[target] = bool(value.strip())
                    for key in (
                        "text_typed_observed", "delivery_confirmed",
                    ):
                        value = getattr(screen_observation, key, None)
                        if isinstance(value, bool):
                            metadata[key] = (
                                metadata.get(key) is True or value is True
                            )
                    if "visible_text_observed" not in metadata:
                        metadata["visible_text_observed"] = metadata.get(
                            "visible_text_available", False,
                        )
                    if "window_text_observed" not in metadata:
                        metadata["window_text_observed"] = metadata.get(
                            "window_text_available", False,
                        )
            previous = self.task.evidence_metadata.get(step_key, {})
            current_status = str(
                getattr(metadata.get("observation_status"), "value",
                        metadata.get("observation_status", ""))
            ).casefold()
            same_attempt = (
                previous.get("plan_id") == metadata.get("plan_id")
                and previous.get("attempt_id") == metadata.get("attempt_id")
            )
            same_application = (
                not metadata.get("application")
                or metadata.get("application") == previous.get("application")
            )
            identity_matches = self._delivery_identity_unchanged(
                previous, metadata,
            )
            if identity_matches:
                for key in (
                    "text_typed_observed", "delivery_confirmed",
                    "input_delivery_confirmed", "text_delivery_confirmed",
                    "action_delivered",
                ):
                    if previous.get(key) is True and metadata.get(key) is not True:
                        metadata[key] = True
            else:
                for key in (
                    "delivery_confirmed", "text_typed_observed",
                    "input_delivery_confirmed", "text_delivery_confirmed",
                    "action_delivered",
                ):
                    metadata.setdefault(key, False)
            preserve_identity = (
                same_attempt
                and same_application
                and previous.get("application_identity_observed") is True
                and current_status in {"partial", "degraded", "unknown"}
            )
            if preserve_identity:
                metadata["application_identity_observed"] = True
                for key in ("application", "hwnd", "active_process_id"):
                    if metadata.get(key) is None:
                        metadata[key] = previous.get(key)
            self.task.evidence_metadata[step_key] = {**previous, **metadata}
        else:
            self.task.evidence_metadata = metadata
        self._record(MemoryEventType.OBSERVATION_UPDATED, summary="Bounded evidence metadata recorded.")

    def get_evidence_metadata(self) -> dict[str, dict[str, Any]]:
        """Return a bounded copy of evidence metadata indexed by step."""
        return {
            key: dict(value)
            for key, value in self.task.evidence_metadata.items()
            if isinstance(value, Mapping)
        }

    def record_recovery(self, started: bool, summary: str) -> None:
        event_type = MemoryEventType.RECOVERY_STARTED if started else MemoryEventType.RECOVERY_COMPLETED
        self._record(event_type, application=self.environment.active_application, summary=self._safe_text(summary, 500))

    def set_confirmation(self, confirmation_id: str, context: str) -> None:
        self.pending_confirmation = {"id": self._safe_text(confirmation_id, 120), "context": self._safe_text(context, 500)}
        self._record(MemoryEventType.CONFIRMATION_REQUIRED, summary="Confirmation required.")

    def resolve_confirmation(self, summary: str = "Confirmation resolved.") -> None:
        self.pending_confirmation = None
        self.pending_repair = None
        self._record(MemoryEventType.CONFIRMATION_RECEIVED, summary=self._safe_text(summary, 500))
        self._record(MemoryEventType.CONFIRMATION_RESOLVED, summary=self._safe_text(summary, 500))

    def cancel(self) -> None:
        self.cancellation_requested = True
        self.pause_requested = False
        self.task.task_state = "cancelled"
        self.pending_confirmation = None
        self.pending_repair = None
        # A cancelled task must not accidentally become resumable merely because
        # a checkpoint exists.  Invalidate the retained checkpoint.
        if self.checkpoints:
            latest = self.checkpoints[-1]
            self.checkpoints[-1] = SafeCheckpoint(
                checkpoint_id=latest.checkpoint_id,
                task_id=latest.task_id,
                goal=latest.goal,
                plan_id=latest.plan_id,
                current_step_id=latest.current_step_id,
                completed_step_ids=latest.completed_step_ids,
                pending_step_ids=latest.pending_step_ids,
                environment=latest.environment,
                created_at=latest.created_at,
                reason=latest.reason,
                task_status="cancelled",
                failed_step_ids=latest.failed_step_ids,
                retry_count=latest.retry_count,
                recovery_count=latest.recovery_count,
                replan_count=latest.replan_count,
                last_action=latest.last_action,
                last_action_result=latest.last_action_result,
                observation_summary=latest.observation_summary,
                active_application=latest.active_application,
                resume_validity="invalid",
                workspace_id=latest.workspace_id,
            )
        self._record(MemoryEventType.TASK_CANCELLED, summary="Task cancelled.")

    def interrupt(self, reason: str = "Task interrupted.") -> None:
        """Compatibility alias for a pause request followed by a safe boundary."""
        if self.request_pause(reason):
            self._record(MemoryEventType.TASK_INTERRUPTED, summary=self._safe_text(reason, 500) or "Task interrupted.")
            self.pause_at_safe_boundary(reason)

    def can_resume(self, *, goal: str | None = None, task_id: str | None = None) -> bool:
        """Return whether the bounded active checkpoint can be resumed.

        A cancelled task is never resumable.  A failed task is resumable only
        when an explicit valid checkpoint exists and the caller requests it.
        """
        if self.task.task_id is None:
            return False
        if task_id is not None and task_id != self.task.task_id:
            return False
        if goal is not None and self.original_goal != goal.strip():
            return False
        if self.task.task_state == "cancelled":
            return False
        if self.task.task_state in {"interrupted", "paused"}:
            checkpoint = self.checkpoint
            return checkpoint is not None and checkpoint.is_resumable
        # A failed task may be explicitly resumed only when a valid checkpoint
        # exists and the checkpoint itself is still marked resumable.
        if self.task.task_state == "failed":
            checkpoint = self.checkpoint
            return checkpoint is not None and checkpoint.is_resumable
        return False

    def request_resume(self, *, environment: EnvironmentFingerprint | None = None) -> ResumeRequest | None:
        checkpoint = self.checkpoint
        if checkpoint is None or not self.can_resume():
            self._record(MemoryEventType.RESUME_REJECTED, summary="No valid paused checkpoint is available.")
            return None
        current = environment or self.environment_fingerprint
        request = ResumeRequest(checkpoint.task_id, checkpoint.checkpoint_id, checkpoint.goal, current)
        self._record(MemoryEventType.TASK_RESUME_REQUESTED, summary="Resume requested for the retained checkpoint.")
        self._record(MemoryEventType.RESUME_REQUESTED, summary="Resume requested for the retained checkpoint.")
        return request

    def revalidate_resume(self, request: ResumeRequest | None = None) -> ResumeResult:
        request = request or self.request_resume()
        checkpoint = self.checkpoint
        if request is None or checkpoint is None or request.task_id != self.task.task_id:
            self._record(MemoryEventType.RESUME_REJECTED, summary="Resume request does not match the active checkpoint.")
            self._record(MemoryEventType.RESUME_REVALIDATION_FAILED, summary="Resume revalidation failed: checkpoint identity mismatch.")
            return ResumeResult(ResumeStatus.INVALID, request, checkpoint, "No valid paused checkpoint is available.")
        if not checkpoint.is_resumable:
            self._record(MemoryEventType.RESUME_REJECTED, summary="Checkpoint is not resumable.")
            self._record(MemoryEventType.RESUME_REVALIDATION_FAILED, summary="Resume revalidation failed: checkpoint is not resumable.")
            return ResumeResult(ResumeStatus.INVALID, request, checkpoint, "Checkpoint is not resumable.")
        if checkpoint.checkpoint_version not in {1, self.CHECKPOINT_VERSION}:
            self._record(MemoryEventType.RESUME_REVALIDATION_FAILED, summary="Resume revalidation failed: unsupported checkpoint version.")
            return ResumeResult(ResumeStatus.INVALID, request, checkpoint, "Checkpoint version is unsupported.")
        completed = set(checkpoint.completed_step_ids)
        verified = set(checkpoint.verified_step_ids)
        if (
            not verified.issubset(completed)
            or len(completed) != len(checkpoint.completed_step_ids)
            or len(verified) != len(checkpoint.verified_step_ids)
            or any(step_id < 1 for step_id in completed)
        ):
            self._record(MemoryEventType.RESUME_REVALIDATION_FAILED, summary="Resume revalidation failed: checkpoint progress is malformed.")
            return ResumeResult(ResumeStatus.INVALID, request, checkpoint, "Checkpoint progress is malformed.")
        self._record(MemoryEventType.RESUME_REVALIDATION_STARTED, summary="Resume revalidation started.")
        # Detect workspace changes specifically.
        if (
            checkpoint.workspace_id is not None
            and request.environment.workspace_id is not None
            and checkpoint.workspace_id != request.environment.workspace_id
        ):
            self._record(MemoryEventType.WORKSPACE_CHANGED, summary="Workspace changed since the checkpoint was created.")
        if not checkpoint.environment.matches(request.environment):
            self._record(MemoryEventType.STALE_CHECKPOINT_DETECTED, summary="Environment changed since the checkpoint was created.")
            self._record(MemoryEventType.RESUME_STALE, summary="Environment changed since the checkpoint was created.")
            self._record(MemoryEventType.RESUME_REVALIDATION_FAILED, summary="Resume revalidation failed: environment changed.")
            return ResumeResult(ResumeStatus.STALE, request, checkpoint, "Environment changed since the checkpoint was created.")
        self._record(MemoryEventType.RESUME_REVALIDATION_PASSED, summary="Checkpoint environment revalidated.")
        self._record(MemoryEventType.RESUME_REVALIDATED, summary="Checkpoint environment revalidated.")
        return ResumeResult(ResumeStatus.UNCHANGED, request, checkpoint, "Checkpoint environment is unchanged.")

    def record_resume_failure(self, summary: str) -> None:
        self._record(MemoryEventType.RESUME_FAILED, summary=self._safe_text(summary, 500) or "Resume failed.")

    def record_resume_rejection(self, summary: str) -> None:
        self._record(MemoryEventType.RESUME_REJECTED, summary=self._safe_text(summary, 500) or "Resume rejected.")

    def record_resume_replanned(self, summary: str = "Stale checkpoint replanned through the validated GoalReplanner.") -> None:
        """Record that a stale checkpoint was replanned through the existing replanner."""
        self._record(MemoryEventType.RESUME_REPLANNED, summary=self._safe_text(summary, 500) or "Stale checkpoint replanned.")

    def resume_task(
        self,
        *,
        environment: EnvironmentFingerprint | None = None,
        force: bool = False,
    ) -> bool:
        """Resume a retained checkpoint without replaying completed steps."""
        if not self.can_resume():
            self._record(MemoryEventType.RESUME_REJECTED, summary="Task is not paused.")
            return False
        validation = self.revalidate_resume(self.request_resume(environment=environment))
        if validation.status is ResumeStatus.STALE and not force:
            return False
        if validation.status is ResumeStatus.INVALID:
            return False
        self.cancellation_requested = False
        self.pause_requested = False
        self.task.task_state = "running"
        self.task.interruption_reason = None
        self._record(MemoryEventType.TASK_RESUMED, summary="Task resumed from the retained checkpoint.")
        return True

    def complete_task(self) -> None:
        self.task.task_state = "completed"
        self._record(MemoryEventType.TASK_COMPLETED, summary="Task completed.")
        self.completed_tasks.append({
            "task_id": self.task.task_id,
            "goal": self.original_goal,
            "normalized_goal": self.normalized_goal,
            "completed_step_ids": list(self.task.completed_step_ids),
            "retry_count": self.task.retry_count,
            "replan_count": self.task.replan_count,
            "completed_at": self._now(),
        })
        self.completed_tasks[:] = self.completed_tasks[-self.MAX_COMPLETED_TASKS:]
        self._persist_durable()

    def request_cancellation(self) -> bool:
        if self.task.task_id is None or self.task.task_state in {"completed", "cancelled"}:
            return False
        self.cancellation_requested = True
        self._record(MemoryEventType.TASK_INTERRUPTED, summary="Cancellation requested.")
        self._persist_durable()
        return True

    def fail_task(self, summary: str = "Task failed.") -> None:
        self.task.task_state = "failed"
        self.task.last_failure_reason = self._safe_text(summary, 500)
        self._record(MemoryEventType.TASK_FAILED, summary=self._safe_text(summary, 500))
        self._persist_durable()

    def set_project_context(self, project: str | None = None, workspace: str | None = None) -> None:
        values = {"project": project, "workspace": workspace}
        self.project_context = {key: self._safe_text(value, 200) for key, value in values.items() if isinstance(value, str) and value.strip()}
        self.project_context = dict(list(self.project_context.items())[: self.MAX_CONTEXT_ITEMS])

    def reset_task(self) -> None:
        self._reset_active_state()

    def snapshot(self) -> WorkingMemorySnapshot:
        task_data = deepcopy(self.task.__dict__)
        task_data["state"] = self.task.task_state
        task_data["current_plan_id"] = self.task.plan_id
        return WorkingMemorySnapshot(
            self.original_goal,
            self.normalized_goal,
            task_data,
            deepcopy(self.environment.__dict__),
            self.last_action,
            self.last_action_result,
            self.last_verification_result,
            self.last_failure_category,
            tuple(deepcopy(self.recent_failures)),
            deepcopy(self.project_context),
            deepcopy(self.pending_confirmation),
            self.cancellation_requested,
            tuple({
                "timestamp": event.timestamp,
                "event_type": event.event_type.value,
                "task_id": event.task_id,
                "step_id": event.step_id,
                "application": event.application,
                "summary": event.summary,
            } for event in self.events),
            tuple(deepcopy(self.completed_tasks)),
            self.plan_id,
            deepcopy(self.current_plan),
            deepcopy(self.replan_context),
            self.checkpoint.to_dict() if self.checkpoint else None,
            tuple(item.to_dict() for item in self.checkpoints),
            self.pause_requested,
            deepcopy(self.pending_repair) if self.pending_repair is not None else None,
            self.active_folder,
            self.active_file,
            self.active_repo,
            tuple(deepcopy(item) for item in self.recent_paths),
        )

    def events_filtered(
        self,
        *,
        event_type: MemoryEventType | str | None = None,
        task_id: str | None = None,
        step_id: int | None = None,
        application: str | None = None,
        limit: int | None = None,
    ) -> tuple[dict[str, Any], ...]:
        """Return bounded, safe event records matching the supplied filters."""
        type_value = event_type.value if isinstance(event_type, MemoryEventType) else event_type
        values = []
        for event in self.events:
            if type_value is not None and event.event_type.value != type_value:
                continue
            if task_id is not None and event.task_id != task_id:
                continue
            if step_id is not None and event.step_id != step_id:
                continue
            if application is not None and event.application != application:
                continue
            values.append({
                "timestamp": event.timestamp,
                "event_type": event.event_type.value,
                "task_id": event.task_id,
                "step_id": event.step_id,
                "application": event.application,
                "summary": event.summary,
            })
        if limit is not None:
            if limit < 0:
                raise ValueError("limit must be non-negative")
            values = values[-limit:] if limit else []
        return tuple(deepcopy(values))

    def filter_events(self, **filters: Any) -> tuple[dict[str, Any], ...]:
        """Compatibility alias for callers that use verb-first naming."""
        return self.events_filtered(**filters)

    def active_path_snapshot(self) -> dict[str, Any]:
        """Return a compact, secret-free snapshot for session checkpoint prompts."""
        snapshot = {
            "active_folder": self.active_folder,
            "active_file": self.active_file,
            "active_repo": self.active_repo,
            "recent_paths": [
                dict(item)
                for item in self.recent_paths[-self.MAX_RECENT_PATHS:]
            ],
        }
        return snapshot

    def restore_active_paths(self, snapshot: Any) -> None:
        if not isinstance(snapshot, dict):
            return
        active_values = {
            "active_folder": snapshot.get("active_folder"),
            "active_file": snapshot.get("active_file"),
            "active_repo": snapshot.get("active_repo"),
        }
        for kind, key in (
            ("folder", "active_folder"),
            ("file", "active_file"),
            ("repo", "active_repo"),
        ):
            value = snapshot.get(key)
            if isinstance(value, str) and value:
                self.record_resolved_path(value, kind)
        entries = snapshot.get("recent_paths")
        if not isinstance(entries, list):
            return
        for entry in entries[-self.MAX_RECENT_PATHS:]:
            if not isinstance(entry, dict):
                continue
            path = entry.get("path")
            kind = entry.get("kind")
            label = entry.get("label")
            if isinstance(path, str) and kind in {"folder", "file", "repo"}:
                self.record_resolved_path(path, kind, label if isinstance(label, str) else None)
        for kind, key in (
            ("folder", "active_folder"),
            ("file", "active_file"),
            ("repo", "active_repo"),
        ):
            value = active_values.get(key)
            if isinstance(value, str) and value:
                self.record_resolved_path(value, kind)

    def _reset_active_state(self) -> None:
        self.original_goal = None
        self.normalized_goal = None
        self.task = TaskContext()
        self.last_action = None
        self.last_action_result = None
        self.last_verification_result = None
        self.last_failure_category = None
        self.recent_failures = []
        self.pending_confirmation = None
        self.cancellation_requested = False
        self.plan_id = None
        self.current_plan = None
        self.replan_context = None
        self.pending_repair = None
        self.pause_requested = False
        self.environment.workspace_id = None
        self.environment.project_id = None

    def record_event(self, event_type: str, *, step_id: int | None = None, application: str | None = None, summary: str = "") -> None:
        """Record a general-purpose event through the safe, bounded event pipeline."""
        if hasattr(MemoryEventType, event_type):
            try:
                enum_type = MemoryEventType[event_type]
            except (KeyError, ValueError):
                enum_type = MemoryEventType.TASK_CREATED
        else:
            enum_type = MemoryEventType.TASK_CREATED
        return self._record(enum_type, step_id=step_id, application=application, summary=summary)

    def _record(self, event_type: MemoryEventType, *, step_id: int | None = None, application: str | None = None, summary: str = "") -> None:
        self.events.append(MemoryEvent(self._now(), event_type, self.task.task_id, step_id, self._safe_text(application, 120), self._safe_text(summary, 500)))
        self.events[:] = self.events[-self.MAX_EVENTS:]

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat()

    @staticmethod
    def _safe_text(value: Any, limit: int) -> str | None:
        return scrub_sensitive_text(value, limit)

    @classmethod
    def _safe_plan(cls, value: Any) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        safe: dict[str, Any] = {}
        for key in ("goal", "original_goal", "summary", "plan_id", "intent"):
            item = value.get(key)
            if isinstance(item, (str, int, float, bool)) or item is None:
                safe[key] = cls._safe_text(item, 500) if isinstance(item, str) else item
        steps = value.get("steps")
        if isinstance(steps, list):
            safe_steps = []
            for item in steps[:20]:
                if not isinstance(item, dict):
                    continue
                safe_step = {}
                for key in (
                    "step_id", "capability", "action", "operation",
                    "application", "verification",
                ):
                    value_item = item.get(key)
                    if isinstance(value_item, (str, int, float, bool)) or value_item is None:
                        safe_step[key] = cls._safe_text(value_item, 160) if isinstance(value_item, str) else value_item
                dependencies = item.get("dependencies")
                if isinstance(dependencies, list):
                    safe_step["dependencies"] = [
                        value for value in dependencies[:12]
                        if type(value) is int and value > 0
                    ]
                bindings = item.get("input_bindings")
                if isinstance(bindings, list):
                    safe_bindings = []
                    for binding in bindings[:8]:
                        if not isinstance(binding, dict):
                            continue
                        safe_binding = {}
                        for key in (
                            "producer_step_id", "producer_capability",
                            "producer_action", "source_field", "token",
                        ):
                            value_item = binding.get(key)
                            if isinstance(value_item, int) and not isinstance(value_item, bool):
                                safe_binding[key] = value_item
                            elif isinstance(value_item, str):
                                safe_binding[key] = cls._safe_text(value_item, 160)
                        consumer_fields = binding.get("consumer_fields")
                        if isinstance(consumer_fields, list):
                            safe_binding["consumer_fields"] = [
                                cls._safe_text(value, 160)
                                for value in consumer_fields[:8]
                                if isinstance(value, str)
                            ]
                        safe_bindings.append(safe_binding)
                    safe_step["input_bindings"] = safe_bindings
                safe_steps.append(safe_step)
            safe["steps"] = safe_steps
        return safe


_runtime_working_memory: WorkingMemory | None = None


def get_working_memory() -> WorkingMemory:
    global _runtime_working_memory
    if _runtime_working_memory is None:
        _runtime_working_memory = WorkingMemory()
    return _runtime_working_memory

    @classmethod
    def _safe_context(cls, value: Any) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        safe: dict[str, Any] = {}
        for key, item in list(value.items())[:20]:
            key_text = cls._safe_text(key, 80)
            if isinstance(item, dict):
                safe[key_text] = cls._safe_context(item)
            elif isinstance(item, list):
                safe[key_text] = [
                    cls._safe_text(entry, 200) if isinstance(entry, str) else entry
                    for entry in item[:20]
                    if isinstance(entry, (str, int, float, bool)) or entry is None
                ]
            elif isinstance(item, (str, int, float, bool)) or item is None:
                safe[key_text] = cls._safe_text(item, 500) if isinstance(item, str) else item
        return safe
