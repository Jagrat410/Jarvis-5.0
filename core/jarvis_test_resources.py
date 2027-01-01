"""Bounded ownership tracking for explicitly authorized runtime resources."""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import math
import os
from pathlib import Path
from threading import RLock
from typing import Any, Callable


@dataclass(frozen=True)
class OwnedProcess:
    resource_id: str
    application: str
    pid: int
    created_at: float
    executable_path: str | None = None


class OwnershipState(str, Enum):
    OWNED = "owned"
    NOT_OWNED = "not_owned"
    RELEASED = "released"
    UNKNOWN = "unknown"
    CONFLICT = "conflict"


@dataclass(frozen=True)
class OwnedResource:
    resource_id: str
    resource_type: str
    identity: str
    task_id: str
    plan_id: str | None
    step_id: int | None
    attempt_id: str | None
    state: OwnershipState = OwnershipState.OWNED
    provenance: str = "runtime"
    cleanup_eligible: bool = False
    metadata: dict[str, Any] | None = None


class ProcessManager:
    def snapshot(self, pid: int) -> float | None:
        raise NotImplementedError

    def snapshot_diagnostic(self, pid: int) -> tuple[float | None, str]:
        created_at = self.snapshot(pid)
        return (
            created_at,
            "valid" if created_at is not None else "process_identity_unavailable",
        )

    def identity_diagnostic(
        self, pid: int,
    ) -> tuple[float | None, str | None, str]:
        created_at, status = self.snapshot_diagnostic(pid)
        return created_at, None, status

    def terminate(self, pid: int) -> bool:
        raise NotImplementedError

    def terminate_owned(
        self, pid: int, created_at: float, executable_path: str | None,
    ) -> tuple[bool, str]:
        current_created, current_executable, status = self.identity_diagnostic(pid)
        if status != "valid" or current_created is None:
            return False, status
        if not OwnedResourceRegistry._same_creation_time(current_created, created_at):
            return False, "process_identity_mismatch"
        if executable_path is not None and (
            current_executable is None
            or not OwnedResourceRegistry._same_executable(
                current_executable, executable_path,
            )
        ):
            return False, "process_identity_mismatch"
        cleaned = self.terminate(pid)
        return bool(cleaned), "cleaned" if cleaned else "termination_failed"


class WindowsProcessManager(ProcessManager):
    def snapshot(self, pid: int) -> float | None:
        return self.snapshot_diagnostic(pid)[0]

    def snapshot_diagnostic(self, pid: int) -> tuple[float | None, str]:
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return None, "process_identity_unavailable"
        try:
            import psutil
        except ImportError:
            return None, "process_identity_unavailable"
        try:
            return float(psutil.Process(pid).create_time()), "valid"
        except psutil.ZombieProcess:
            return None, "process_zombie"
        except psutil.NoSuchProcess:
            return None, "process_exited"
        except psutil.AccessDenied:
            return None, "process_access_denied"

    def identity_diagnostic(
        self, pid: int,
    ) -> tuple[float | None, str | None, str]:
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return None, None, "process_identity_unavailable"
        try:
            import psutil
        except ImportError:
            return None, None, "process_identity_unavailable"
        try:
            process = psutil.Process(pid)
            return float(process.create_time()), process.exe(), "valid"
        except psutil.ZombieProcess:
            return None, None, "process_zombie"
        except psutil.NoSuchProcess:
            return None, None, "process_exited"
        except psutil.AccessDenied:
            return None, None, "process_access_denied"

    def terminate(self, pid: int) -> bool:
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return False
        try:
            import psutil
        except ImportError:
            return False
        try:
            process = psutil.Process(pid)
            process.terminate()
            process.wait(timeout=5)
            return not process.is_running()
        except (psutil.NoSuchProcess, psutil.AccessDenied,
                psutil.TimeoutExpired, psutil.ZombieProcess):
            return False

    def terminate_owned(
        self, pid: int, created_at: float, executable_path: str | None,
    ) -> tuple[bool, str]:
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return False, "process_identity_unavailable"
        try:
            import psutil
        except ImportError:
            return False, "process_identity_unavailable"
        try:
            process = psutil.Process(pid)
            current_created = float(process.create_time())
            current_executable = process.exe()
        except psutil.ZombieProcess:
            return False, "process_zombie"
        except psutil.NoSuchProcess:
            return False, "process_exited"
        except psutil.AccessDenied:
            return False, "process_access_denied"
        if (
            not OwnedResourceRegistry._same_creation_time(
                current_created, created_at,
            )
            or not executable_path
            or not OwnedResourceRegistry._same_executable(
                current_executable, executable_path,
            )
        ):
            return False, "process_identity_mismatch"
        try:
            process.terminate()
            process.wait(timeout=5)
            running = process.is_running()
            return not running, "termination_failed" if running else "cleaned"
        except psutil.ZombieProcess:
            return False, "process_zombie"
        except psutil.NoSuchProcess:
            return True, "cleaned"
        except psutil.AccessDenied:
            return False, "process_access_denied"
        except psutil.TimeoutExpired:
            return False, "termination_failed"


class OwnedResourceRegistry:
    """Track exact process and callback-managed resource ownership identities."""

    def __init__(self, manager: ProcessManager | None = None):
        self._lock = RLock()
        self.manager = manager or WindowsProcessManager()
        self._owned: dict[str, OwnedProcess] = {}
        self._resources: dict[str, OwnedResource] = {}
        self._cleanup_handlers: dict[str, Callable[[], bool]] = {}
        self._cleanup_diagnostics: dict[str, dict[str, Any]] = {}
        self._live_screen_sessions: dict[str, bool] = {}
        self._acceptance_store: Any | None = None

    def bind_acceptance_store(self, store: Any) -> None:
        if not callable(getattr(store, "persist_resource_records", None)):
            raise ValueError("acceptance store cannot persist resource ownership")
        with self._lock:
            self._acceptance_store = store

    def _persist_task_resources(self, task_id: str) -> None:
        if self._acceptance_store is None:
            return
        records = [
            self._acceptance_record(resource)
            for resource in self.resource_records
            if resource.task_id == task_id and resource.resource_type == "process"
        ]
        self._acceptance_store.persist_resource_records(task_id, records)

    @staticmethod
    def _acceptance_record(resource: OwnedResource) -> dict[str, Any]:
        metadata = resource.metadata or {}
        return {
            "resource_id": resource.resource_id,
            "task_id": resource.task_id,
            "plan_id": resource.plan_id,
            "step_id": resource.step_id,
            "attempt_id": resource.attempt_id,
            "resource_type": resource.resource_type,
            "pid": metadata.get("pid"),
            "executable_path": metadata.get("executable_path"),
            "created_at": metadata.get("created_at"),
            "expected_application": metadata.get("application"),
            "ownership_state": resource.state.value,
            "cleanup_eligible": resource.cleanup_eligible,
            "cleanup_status": metadata.get("cleanup_status", "not_attempted"),
            "identity_validation": metadata.get("identity_validation"),
            "cleanup_result": metadata.get("cleanup_result"),
        }

    def acceptance_records(self, task_id: str) -> tuple[dict[str, Any], ...]:
        return tuple(
            self._acceptance_record(resource)
            for resource in self.resource_records
            if resource.task_id == task_id
        )

    def restore_persisted_task_resources(self, task_id: str) -> bool:
        """Restore only claims whose exact process identity still validates."""
        store = self._acceptance_store
        if store is None:
            return True
        records = store.load_resource_records(task_id)
        valid = True
        with self._lock:
            for record in records:
                if not isinstance(record, dict) or record.get("task_id") != task_id:
                    valid = False
                    continue
                resource_id = record.get("resource_id")
                pid = record.get("pid")
                created_at = record.get("created_at")
                executable_path = record.get("executable_path")
                application = record.get("expected_application")
                plan_id = record.get("plan_id")
                step_id = record.get("step_id")
                attempt_id = record.get("attempt_id")
                if (
                    not isinstance(resource_id, str) or not resource_id
                    or isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0
                    or isinstance(created_at, bool)
                    or not isinstance(created_at, (int, float))
                    or not math.isfinite(created_at)
                    or not isinstance(executable_path, str) or not executable_path
                    or len(executable_path) > 2048
                    or not isinstance(application, str) or not application
                    or not isinstance(plan_id, str) or not plan_id
                    or isinstance(step_id, bool) or not isinstance(step_id, int)
                    or step_id < 1
                    or not isinstance(attempt_id, str) or not attempt_id
                    or record.get("resource_type") != "process"
                ):
                    valid = False
                    continue
                if record.get("ownership_state") == OwnershipState.RELEASED.value:
                    state = OwnershipState.RELEASED
                    cleanup_eligible = False
                elif (
                    record.get("ownership_state") == OwnershipState.OWNED.value
                    and record.get("cleanup_eligible") is True
                ):
                    current_created, current_executable, status = (
                        self._identity_diagnostic(pid)
                    )
                    if status == "process_exited":
                        state = OwnershipState.OWNED
                        cleanup_eligible = True
                    elif (
                        status != "valid"
                        or current_created is None
                        or current_executable is None
                        or not self._same_creation_time(current_created, created_at)
                        or not self._same_executable(
                            current_executable, executable_path,
                        )
                    ):
                        state = OwnershipState.UNKNOWN
                        cleanup_eligible = False
                        valid = False
                    else:
                        state = OwnershipState.OWNED
                        cleanup_eligible = True
                else:
                    valid = False
                    continue

                existing = self._resources.get(resource_id)
                if existing is not None:
                    if (
                        existing.task_id != task_id
                        or existing.plan_id != plan_id
                        or existing.step_id != step_id
                        or existing.attempt_id != attempt_id
                        or (existing.metadata or {}).get("pid") != pid
                    ):
                        valid = False
                    continue
                resource = OwnedResource(
                    resource_id=resource_id,
                    resource_type="process",
                    identity=f"pid:{pid}:created:{float(created_at):.6f}",
                    task_id=task_id,
                    plan_id=plan_id,
                    step_id=step_id,
                    attempt_id=attempt_id,
                    state=state,
                    cleanup_eligible=cleanup_eligible,
                    metadata={
                        "pid": pid,
                        "created_at": float(created_at),
                        "executable_path": executable_path,
                        "application": application,
                        "cleanup_status": record.get(
                            "cleanup_status", "not_attempted",
                        ),
                        "identity_validation": (
                            "valid" if state is OwnershipState.OWNED
                            else "ambiguous"
                        ),
                        "cleanup_result": record.get("cleanup_result"),
                        "restored_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
                self._resources[resource_id] = resource
                if state is OwnershipState.OWNED:
                    self._owned[resource_id] = OwnedProcess(
                        resource_id,
                        application.casefold(),
                        pid,
                        float(created_at),
                        executable_path,
                    )
        return valid

    def _identity_diagnostic(
        self, pid: int,
    ) -> tuple[float | None, str | None, str]:
        try:
            identity_diagnostic = getattr(self.manager, "identity_diagnostic", None)
            if callable(identity_diagnostic):
                return identity_diagnostic(pid)
            created_at, status = self.manager.snapshot_diagnostic(pid)
            return created_at, None, status
        except Exception:
            return None, None, "process_identity_unavailable"

    def _terminate_owned_process(
        self, pid: int, created_at: float, executable_path: str | None,
    ) -> tuple[bool, str]:
        terminate_owned = getattr(self.manager, "terminate_owned", None)
        if callable(terminate_owned):
            outcome = terminate_owned(pid, created_at, executable_path)
            if (
                isinstance(outcome, tuple)
                and len(outcome) == 2
                and isinstance(outcome[0], bool)
                and isinstance(outcome[1], str)
            ):
                return outcome
            cleaned = bool(outcome)
        else:
            cleaned = bool(self.manager.terminate(pid))
        return cleaned, "cleaned" if cleaned else "termination_failed"

    @staticmethod
    def _same_creation_time(left: float, right: float) -> bool:
        return abs(float(left) - float(right)) < 0.01

    @staticmethod
    def _same_executable(left: str, right: str) -> bool:
        return os.path.normcase(os.path.normpath(left)) == os.path.normcase(
            os.path.normpath(right)
        )

    @property
    def cleanup_diagnostics(self) -> tuple[dict[str, Any], ...]:
        with self._lock:
            return tuple(dict(item) for item in self._cleanup_diagnostics.values())

    def _record_cleanup(
        self, resource_id: str, reason: str, resource: OwnedResource | None,
    ) -> None:
        safe_reasons = {
            "cleaned", "resource_not_found", "resource_not_owned",
            "process_exited", "process_access_denied", "process_zombie",
            "process_identity_unavailable", "process_identity_mismatch",
            "termination_failed", "cleanup_handler_unavailable",
            "cleanup_handler_failed", "unknown",
        }
        record: dict[str, Any] = {
            "resource_id": resource_id[:256] if isinstance(resource_id, str) else "",
            "reason": reason if reason in safe_reasons else "unknown",
            "cleaned": reason == "cleaned",
        }
        if resource is not None:
            record.update({
                "task_id": resource.task_id[:160],
                "plan_id": resource.plan_id[:160] if resource.plan_id else None,
                "step_id": (
                    resource.step_id
                    if isinstance(resource.step_id, int)
                    and not isinstance(resource.step_id, bool)
                    else None
                ),
                "attempt_id": resource.attempt_id[:160] if resource.attempt_id else None,
            })
        self._cleanup_diagnostics[record["resource_id"]] = record
        while len(self._cleanup_diagnostics) > 64:
            self._cleanup_diagnostics.pop(next(iter(self._cleanup_diagnostics)))

    def claim_process(
        self,
        resource_id: str,
        pid: int | None,
        *,
        application: str = "unknown",
    ) -> OwnedProcess | None:
        if not isinstance(resource_id, str) or not resource_id.strip():
            raise ValueError("resource_id is required")
        if not isinstance(application, str) or not application.strip():
            raise ValueError("application is required")
        if pid is None:
            return None
        created_at, executable_path, status = self._identity_diagnostic(pid)
        if status != "valid" or created_at is None:
            return None
        with self._lock:
            current = self._owned.get(resource_id.strip())
            if current is not None:
                if current.pid != pid or not self.owns(resource_id.strip(), pid):
                    raise RuntimeError("resource ownership conflict")
                raise ValueError("resource is already owned")
            owned = OwnedProcess(
                resource_id.strip(), application.strip().casefold(), pid,
                created_at, executable_path,
            )
            self._owned[owned.resource_id] = owned
            return owned

    def claim_launched_process(
        self,
        resource_id: str,
        pid: int | None,
        *,
        application: str,
        task_id: str,
        plan_id: str,
        step_id: int,
        attempt_id: str,
        workspace_id: str | None = None,
        screen_observation_scope: str | None = None,
        launched_after: float | None = None,
        window_handle: int | None = None,
    ) -> OwnedResource | None:
        """Claim only the exact process identity just launched by JARVIS."""
        if (
            screen_observation_scope is not None
            and screen_observation_scope != "full_desktop"
        ):
            raise ValueError("screen observation scope is invalid")
        if (
            window_handle is not None
            and (
                isinstance(window_handle, bool)
                or not isinstance(window_handle, int)
                or window_handle <= 0
            )
        ):
            raise ValueError("window_handle must be a positive integer")
        try:
            owned = self.claim_process(
                resource_id, pid, application=application,
            )
        except Exception:
            if (
                pid is not None
                and isinstance(launched_after, (int, float))
                and not isinstance(launched_after, bool)
                and math.isfinite(launched_after)
            ):
                created_at, executable_path, status = self._identity_diagnostic(pid)
                if (
                    status == "valid"
                    and created_at is not None
                    and created_at >= launched_after
                ):
                    self._cleanup_unregistered_pid(
                        resource_id, pid, created_at, executable_path,
                    )
            raise
        if owned is None:
            return None
        if (
            launched_after is not None
            and (
                isinstance(launched_after, bool)
                or not isinstance(launched_after, (int, float))
                or not math.isfinite(launched_after)
                or owned.created_at < launched_after
            )
        ):
            self._owned.pop(owned.resource_id, None)
            return None
        try:
            if self._acceptance_store is not None and not owned.executable_path:
                resource = self.claim_resource(
                    resource_id,
                    resource_type="process",
                    identity=f"pid:{owned.pid}:created:{owned.created_at:.6f}",
                    task_id=task_id,
                    plan_id=plan_id,
                    step_id=step_id,
                    attempt_id=attempt_id,
                    cleanup_eligible=False,
                    state=OwnershipState.UNKNOWN,
                    metadata={
                        "pid": owned.pid,
                        "created_at": owned.created_at,
                        "executable_path": None,
                        "application": owned.application,
                        "cleanup_status": "not_attempted",
                        "identity_validation": "process_identity_unavailable",
                    },
                )
                self._owned.pop(owned.resource_id, None)
                return resource
            return self.claim_resource(
                resource_id,
                resource_type="process",
                identity=f"pid:{owned.pid}:created:{owned.created_at:.6f}",
                task_id=task_id,
                plan_id=plan_id,
                step_id=step_id,
                attempt_id=attempt_id,
                cleanup_eligible=True,
                metadata={
                    "pid": owned.pid,
                    "created_at": owned.created_at,
                    "executable_path": owned.executable_path,
                    "application": owned.application,
                    "cleanup_status": "not_attempted",
                    "identity_validation": "valid",
                    "workspace_id": workspace_id,
                    **(
                        {"window_handle": window_handle}
                        if window_handle is not None else {}
                    ),
                    **(
                        {"screen_observation_scope": screen_observation_scope}
                        if screen_observation_scope is not None else {}
                    ),
                },
            )
        except Exception:
            self._cleanup_unregistered_process(owned)
            with self._lock:
                self._owned.pop(owned.resource_id, None)
                self._resources.pop(owned.resource_id, None)
            raise

    def _cleanup_unregistered_process(self, owned: OwnedProcess) -> bool:
        """Dispose an exact launched process if its ownership record cannot be completed."""
        if self._acceptance_store is not None and not owned.executable_path:
            self._record_cleanup(
                owned.resource_id, "process_identity_unavailable", None,
            )
            return False
        identity_status = self.process_identity_status(
            owned.resource_id, owned.pid,
        )
        if identity_status != "valid":
            self._record_cleanup(
                owned.resource_id, identity_status, None,
            )
            return False
        try:
            cleaned, _cleanup_status = self._terminate_owned_process(
                owned.pid, owned.created_at, owned.executable_path,
            )
        except Exception:
            cleaned = False
        if cleaned:
            with self._lock:
                if self._owned.get(owned.resource_id) == owned:
                    self._owned.pop(owned.resource_id, None)
            self._record_cleanup(owned.resource_id, "cleaned", None)
        else:
            self._record_cleanup(owned.resource_id, "termination_failed", None)
        return cleaned

    def _cleanup_unregistered_pid(
        self, resource_id: str, pid: int, created_at: float,
        executable_path: str | None,
    ) -> bool:
        """Clean a launch rejected before a resource ID could be claimed."""
        current, current_executable, status = self._identity_diagnostic(pid)
        if (
            status != "valid"
            or current is None
            or not self._same_creation_time(current, created_at)
            or (
                executable_path is not None
                and (
                    current_executable is None
                    or not self._same_executable(
                        current_executable, executable_path,
                    )
                )
            )
        ):
            reason = (
                status if status in {
                    "process_exited", "process_access_denied", "process_zombie",
                    "process_identity_unavailable",
                } else "process_identity_mismatch"
            )
            self._record_cleanup(resource_id, reason, None)
            return False
        try:
            cleaned, _cleanup_status = self._terminate_owned_process(
                pid, created_at, executable_path,
            )
        except Exception:
            cleaned = False
        self._record_cleanup(
            resource_id, "cleaned" if cleaned else "termination_failed", None,
        )
        return cleaned

    def get_or_create_screen_observation_session(
        self,
        *,
        task_id: str,
        plan_id: str,
        step_id: int,
        attempt_id: str,
        resource_id: str | None = None,
    ) -> OwnedResource:
        """Create an exact-step live session token for full-desktop observation."""
        if (
            not isinstance(task_id, str) or not task_id.strip()
            or not isinstance(plan_id, str) or not plan_id.strip()
            or isinstance(step_id, bool) or not isinstance(step_id, int)
            or step_id < 1
            or not isinstance(attempt_id, str) or not attempt_id.strip()
            or (
                resource_id is not None
                and (
                    not isinstance(resource_id, str)
                    or not resource_id.strip()
                    or len(resource_id) > 256
                )
            )
        ):
            raise ValueError("Complete screen-session ownership identity is required.")
        with self._lock:
            for resource in self._resources.values():
                if (
                    resource.resource_type == "screen_observation_session"
                    and resource.state is OwnershipState.OWNED
                    and resource.task_id == task_id
                    and resource.plan_id == plan_id
                    and resource.step_id == step_id
                    and resource.attempt_id == attempt_id
                    and (resource_id is None or resource.resource_id == resource_id)
                    and self._live_screen_sessions.get(resource.resource_id) is True
                ):
                    return resource

            from uuid import uuid4

            resource_id = resource_id or f"screen-session-{uuid4().hex}"
            if resource_id in self._resources:
                raise RuntimeError("screen observation session resource ID is already registered")
            session_state = {"live": True}

            def close_session() -> bool:
                with self._lock:
                    if not session_state["live"]:
                        return False
                    session_state["live"] = False
                    self._live_screen_sessions[resource_id] = False
                    return True

            resource = self.claim_resource(
                resource_id,
                resource_type="screen_observation_session",
                identity=f"screen-session:{uuid4().hex}",
                task_id=task_id,
                plan_id=plan_id,
                step_id=step_id,
                attempt_id=attempt_id,
                cleanup_eligible=True,
                metadata={"screen_observation_scope": "full_desktop"},
            )
            self._live_screen_sessions[resource_id] = True
            self._cleanup_handlers[resource_id] = close_session
            return resource

    def screen_observation_session_is_live(
        self,
        resource_id: str,
        *,
        task_id: str,
        plan_id: str,
        step_id: int,
        attempt_id: str,
    ) -> bool:
        with self._lock:
            resource = self._resources.get(resource_id)
            return bool(
                resource is not None
                and resource.resource_type == "screen_observation_session"
                and resource.state is OwnershipState.OWNED
                and resource.cleanup_eligible
                and resource.task_id == task_id
                and resource.plan_id == plan_id
                and resource.step_id == step_id
                and resource.attempt_id == attempt_id
                and self._live_screen_sessions.get(resource_id) is True
                and self._cleanup_handlers.get(resource_id) is not None
            )

    def owns(self, resource_id: str, pid: int) -> bool:
        return self.process_identity_status(resource_id, pid) == "valid"

    def process_identity_status(self, resource_id: str, pid: int) -> str:
        """Return a bounded process ownership/identity outcome without relaxing it."""
        with self._lock:
            owned = self._owned.get(resource_id)
            if owned is None or owned.pid != pid:
                return "resource_not_owned"
            current, executable_path, status = self._identity_diagnostic(pid)
            if status != "valid" or current is None:
                return status if status in {
                    "process_exited", "process_access_denied", "process_zombie",
                    "process_identity_unavailable",
                } else "process_identity_unavailable"
            if not abs(current - owned.created_at) < 0.01:
                return "process_identity_mismatch"
            if owned.executable_path is not None and (
                executable_path is None
                or not self._same_executable(
                    executable_path, owned.executable_path,
                )
            ):
                return "process_identity_mismatch"
            return "valid"

    def _update_process_cleanup(
        self,
        resource_id: str,
        resource: OwnedResource,
        *,
        status: str,
        result: str | None,
        identity_validation: str,
        state: OwnershipState | None = None,
        cleanup_eligible: bool | None = None,
    ) -> OwnedResource:
        metadata = dict(resource.metadata or {})
        metadata.update({
            "cleanup_status": status,
            "cleanup_result": result,
            "identity_validation": identity_validation,
        })
        updated = OwnedResource(
            **{
                **resource.__dict__,
                "state": state if state is not None else resource.state,
                "cleanup_eligible": (
                    cleanup_eligible
                    if cleanup_eligible is not None
                    else resource.cleanup_eligible
                ),
                "metadata": metadata,
            }
        )
        self._resources[resource_id] = updated
        self._persist_task_resources(resource.task_id)
        return updated

    def cleanup(self, resource_id: str) -> bool:
        with self._lock:
            owned = self._owned.get(resource_id)
            if owned is None:
                resource = self._resources.get(resource_id)
                cleanup_handler = self._cleanup_handlers.get(resource_id)
                if resource is None:
                    self._record_cleanup(resource_id, "resource_not_found", None)
                    return False
                if resource.state is not OwnershipState.OWNED:
                    self._record_cleanup(resource_id, "resource_not_owned", resource)
                    return False
                if not resource.cleanup_eligible or cleanup_handler is None:
                    self._record_cleanup(
                        resource_id, "cleanup_handler_unavailable", resource,
                    )
                    return False
                try:
                    cleaned = bool(cleanup_handler())
                except Exception:
                    self._record_cleanup(
                        resource_id, "cleanup_handler_failed", resource,
                    )
                    return False
                if cleaned:
                    self._cleanup_handlers.pop(resource_id, None)
                    self._resources[resource_id] = OwnedResource(
                        **{**resource.__dict__, "state": OwnershipState.RELEASED,
                           "cleanup_eligible": False}
                    )
                    self._record_cleanup(resource_id, "cleaned", resource)
                else:
                    self._record_cleanup(resource_id, "termination_failed", resource)
                return cleaned
            resource = self._resources.get(resource_id)
            identity_status = self.process_identity_status(resource_id, owned.pid)
            if identity_status != "valid":
                if resource is not None:
                    try:
                        absent = identity_status == "process_exited"
                        self._update_process_cleanup(
                            resource_id,
                            resource,
                            status="released" if absent else "ambiguous",
                            result="confirmed_absent" if absent else identity_status,
                            identity_validation=identity_status,
                            state=(
                                OwnershipState.RELEASED
                                if absent else OwnershipState.UNKNOWN
                            ),
                            cleanup_eligible=False,
                        )
                    except (OSError, TypeError, ValueError):
                        pass
                if identity_status == "process_exited":
                    self._owned.pop(resource_id, None)
                self._record_cleanup(
                    resource_id, identity_status, resource,
                )
                return False
            if resource is not None:
                try:
                    resource = self._update_process_cleanup(
                        resource_id,
                        resource,
                        status="attempted",
                        result=None,
                        identity_validation="valid",
                    )
                except (OSError, TypeError, ValueError):
                    self._record_cleanup(
                        resource_id, "process_identity_unavailable", resource,
                    )
                    return False
            try:
                cleaned, exact_cleanup_status = self._terminate_owned_process(
                    owned.pid, owned.created_at, owned.executable_path,
                )
            except Exception:
                if resource is not None:
                    try:
                        self._update_process_cleanup(
                            resource_id,
                            resource,
                            status="failed",
                            result="termination_failed",
                            identity_validation="valid",
                        )
                    except (OSError, TypeError, ValueError):
                        pass
                self._record_cleanup(resource_id, "termination_failed", resource)
                return False
            if not cleaned and exact_cleanup_status == "process_exited":
                self._owned.pop(resource_id, None)
                if resource is not None:
                    try:
                        self._update_process_cleanup(
                            resource_id,
                            resource,
                            status="released",
                            result="confirmed_absent",
                            identity_validation="process_exited",
                            state=OwnershipState.RELEASED,
                            cleanup_eligible=False,
                        )
                    except (OSError, TypeError, ValueError):
                        self._record_cleanup(
                            resource_id, "process_identity_unavailable", resource,
                        )
                        return False
                self._record_cleanup(resource_id, "process_exited", resource)
                return False
            if not cleaned and exact_cleanup_status not in {
                "termination_failed",
            }:
                if resource is not None:
                    try:
                        self._update_process_cleanup(
                            resource_id,
                            resource,
                            status="ambiguous",
                            result=exact_cleanup_status,
                            identity_validation=exact_cleanup_status,
                            state=OwnershipState.UNKNOWN,
                            cleanup_eligible=False,
                        )
                    except (OSError, TypeError, ValueError):
                        pass
                self._record_cleanup(
                    resource_id, exact_cleanup_status, resource,
                )
                return False
            if cleaned:
                self._owned.pop(resource_id, None)
                if resource is not None:
                    try:
                        self._update_process_cleanup(
                            resource_id,
                            resource,
                            status="released",
                            result="cleaned",
                            identity_validation="valid",
                            state=OwnershipState.RELEASED,
                            cleanup_eligible=False,
                        )
                    except (OSError, TypeError, ValueError):
                        self._record_cleanup(
                            resource_id, "process_identity_unavailable", resource,
                        )
                        return False
                self._record_cleanup(resource_id, "cleaned", resource)
            else:
                if resource is not None:
                    try:
                        self._update_process_cleanup(
                            resource_id,
                            resource,
                            status="failed",
                            result="termination_failed",
                            identity_validation="valid",
                        )
                    except (OSError, TypeError, ValueError):
                        pass
                self._record_cleanup(resource_id, "termination_failed", resource)
            return cleaned

    def claim_resource(
        self,
        resource_id: str,
        *,
        resource_type: str,
        identity: str,
        task_id: str,
        plan_id: str | None = None,
        step_id: int | None = None,
        attempt_id: str | None = None,
        cleanup_eligible: bool = False,
        provenance: str = "runtime",
        state: OwnershipState = OwnershipState.OWNED,
        metadata: dict[str, Any] | None = None,
    ) -> OwnedResource:
        values = (resource_id, resource_type, identity, task_id, provenance)
        if any(not isinstance(value, str) or not value.strip() for value in values):
            raise ValueError("resource ownership identity is required")
        with self._lock:
            if resource_id in self._resources:
                current = self._resources[resource_id]
                if current.state == OwnershipState.OWNED and (
                    current.task_id != task_id or current.plan_id != plan_id
                ):
                    raise RuntimeError("resource ownership conflict")
                raise ValueError("resource is already registered")
            resource = OwnedResource(
                resource_id.strip(), resource_type.strip(), identity.strip(),
                task_id.strip(), plan_id.strip() if isinstance(plan_id, str) and plan_id.strip() else None,
                step_id, attempt_id.strip() if isinstance(attempt_id, str) and attempt_id.strip() else None,
                state=state, cleanup_eligible=bool(cleanup_eligible), provenance=provenance.strip(),
                metadata=dict(metadata or {}),
            )
            self._resources[resource.resource_id] = resource
            if resource.resource_type == "process":
                self._persist_task_resources(resource.task_id)
            return resource

    def register_cleanup_handler(
        self, resource_id: str, cleanup: Callable[[], bool]
    ) -> None:
        """Bind cleanup to an already-owned resource identity."""
        if not callable(cleanup):
            raise ValueError("resource cleanup handler must be callable")
        with self._lock:
            resource = self._resources.get(resource_id)
            if (
                resource is None
                or resource.state is not OwnershipState.OWNED
                or not resource.cleanup_eligible
            ):
                raise RuntimeError("cleanup requires an owned cleanup-eligible resource")
            if resource_id in self._cleanup_handlers:
                raise ValueError("resource cleanup handler is already registered")
            self._cleanup_handlers[resource_id] = cleanup

    def get_resource(self, resource_id: str) -> OwnedResource | None:
        with self._lock:
            return self._resources.get(resource_id)

    def owns_resource(
        self, resource_id: str, *, task_id: str, plan_id: str | None = None,
        step_id: int | None = None, attempt_id: str | None = None,
    ) -> bool:
        with self._lock:
            resource = self._resources.get(resource_id)
            return bool(
                resource and resource.state == OwnershipState.OWNED
                and resource.task_id == task_id and resource.plan_id == plan_id
                and (step_id is None or resource.step_id == step_id)
                and (attempt_id is None or resource.attempt_id == attempt_id)
            )

    def release_resource(self, resource_id: str, *, task_id: str,
                         plan_id: str | None = None) -> bool:
        with self._lock:
            resource = self._resources.get(resource_id)
            if not resource or not self.owns_resource(resource_id, task_id=task_id, plan_id=plan_id):
                return False
            self._resources[resource_id] = OwnedResource(
                **{**resource.__dict__, "state": OwnershipState.RELEASED,
                   "cleanup_eligible": False}
            )
            self._cleanup_handlers.pop(resource_id, None)
            if resource.resource_type == "process":
                self._persist_task_resources(resource.task_id)
            return True

    def cleanup_all(self) -> dict[str, bool]:
        with self._lock:
            resource_ids = list(self._owned)
            resource_ids.extend(
                resource.resource_id
                for resource in self._resources.values()
                if resource.cleanup_eligible
                and resource.state is OwnershipState.OWNED
                and resource.resource_id not in self._owned
            )
        return {resource_id: self.cleanup(resource_id) for resource_id in resource_ids}

    @property
    def owned_resources(self) -> tuple[OwnedProcess, ...]:
        return tuple(self._owned.values())

    @property
    def resource_records(self) -> tuple[OwnedResource, ...]:
        return tuple(self._resources.values())


__all__ = [
    "OwnedProcess", "OwnedResource", "OwnershipState", "ProcessManager",
    "WindowsProcessManager", "OwnedResourceRegistry",
]
