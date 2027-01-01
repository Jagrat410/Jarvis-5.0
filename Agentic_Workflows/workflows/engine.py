"""Sequential workflow execution with bounded retries and confirmation gates."""

from __future__ import annotations

import re
import threading
import time
import uuid
from typing import Any

from Agentic_Workflows.connectors.registry import (
    ConnectorError,
    ConnectorRegistry,
    ConnectorSpec,
)

from .definition import (
    WorkflowDefinition,
    WorkflowValidationError,
    validate_json_value,
)
from .store import WorkflowStore, utc_now

_REFERENCE = re.compile(r"^\$(input|steps)\.([a-z][a-z0-9_-]*)(?:\.output)?$")


def _show_reference(value: Any) -> str:
    rendered = repr(value)
    return rendered if len(rendered) <= 160 else rendered[:157] + "..."


class WorkflowEngine:
    """Run validated definitions using an explicit connector allowlist."""

    def __init__(
        self,
        root: str,
        connectors: ConnectorRegistry,
        *,
        gateway=None,
        logger=None,
    ) -> None:
        self.store = WorkflowStore(root)
        self.connectors = connectors
        self.gateway = gateway
        self.logger = logger
        self._lock = threading.RLock()
        self._pending_confirmations: dict[str, Any] = {}

    def validate(self, definition: WorkflowDefinition | dict[str, Any]) -> dict[str, Any]:
        workflow = (
            definition
            if isinstance(definition, WorkflowDefinition)
            else WorkflowDefinition.from_dict(definition)
        )
        workflow.validate()
        missing = []
        for step in workflow.steps:
            try:
                self.connectors.get(step.connector)
            except ConnectorError:
                missing.append(step.connector)
        if missing:
            registered = ", ".join(self.connectors.names()) or "(none)"
            raise WorkflowValidationError(
                f"workflow field 'steps[].connector' contains unregistered value(s) "
                f"{sorted(set(missing))!r}; registered connector names are "
                f"[{registered}]. Register each connector before creating or running "
                "the workflow."
            )
        return {
            "valid": True,
            "workflow_id": workflow.id,
            "step_count": len(workflow.steps),
            "connectors": sorted({step.connector for step in workflow.steps}),
        }

    def create(self, definition: WorkflowDefinition | dict[str, Any]) -> dict[str, Any]:
        workflow = (
            definition
            if isinstance(definition, WorkflowDefinition)
            else WorkflowDefinition.from_dict(definition)
        )
        validation = self.validate(workflow)
        path = self.store.save_definition(workflow)
        return {**validation, "path": str(path)}

    def run(
        self,
        workflow_id: str,
        inputs: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        definition = self.store.get_definition(workflow_id)
        self.validate(definition)
        if inputs is not None and not isinstance(inputs, dict):
            raise WorkflowValidationError(
                f"run field 'inputs' has value {inputs!r}; expected an object mapping "
                "string input names to JSON-compatible values."
            )
        safe_inputs = {} if inputs is None else inputs
        if any(not isinstance(key, str) for key in safe_inputs):
            raise WorkflowValidationError(
                f"run field 'inputs' has keys {list(safe_inputs)!r}; expected "
                "string input names."
            )
        validate_json_value(safe_inputs, "run field 'inputs'")
        record = {
            "run_id": f"r{uuid.uuid4().hex}",
            "workflow_id": definition.id,
            "workflow_name": definition.name,
            "status": "running",
            "inputs": safe_inputs,
            "steps": {},
            "events": [],
            "started_at": utc_now(),
            "completed_at": None,
            "error": None,
            "pending_step_id": None,
            "pending_step_index": None,
        }
        self._event(record, "run_started", {"workflow_id": definition.id})
        self._save(record)
        return self._continue(record, definition, 0)

    def status(self, run_id: str) -> dict[str, Any]:
        return self.store.get_run(run_id)

    def resume(self, run_id: str) -> dict[str, Any]:
        """Restore a persisted confirmation wait and request HUD approval again."""
        record = self.store.get_run(run_id)
        if record.get("status") != "awaiting_confirmation":
            raise WorkflowValidationError(
                f"run_id {run_id!r} has status {record.get('status')!r}; "
                "resume is allowed only when status is 'awaiting_confirmation'."
            )
        if run_id in self._pending_confirmations:
            return self.store.get_run(run_id)

        definition = self.store.get_definition(record["workflow_id"])
        pending_step_id = record.get("pending_step_id")
        pending_index = record.get("pending_step_index")
        if not isinstance(pending_step_id, str):
            waiting_steps = [
                (index, step.id)
                for index, step in enumerate(definition.steps)
                if record.get("steps", {}).get(step.id, {}).get("status")
                == "awaiting_confirmation"
            ]
            if len(waiting_steps) != 1:
                raise WorkflowValidationError(
                    f"run_id {run_id!r} is awaiting confirmation but has "
                    f"{len(waiting_steps)} waiting steps; expected exactly one."
                )
            pending_index, pending_step_id = waiting_steps[0]
        if (
            isinstance(pending_index, bool)
            or not isinstance(pending_index, int)
            or not 0 <= pending_index < len(definition.steps)
            or definition.steps[pending_index].id != pending_step_id
        ):
            matches = [
                index
                for index, step in enumerate(definition.steps)
                if step.id == pending_step_id
            ]
            if len(matches) != 1:
                raise WorkflowValidationError(
                    f"run_id {run_id!r} references pending step_id "
                    f"{pending_step_id!r}, which is not present in workflow "
                    f"{definition.id!r}."
                )
            pending_index = matches[0]
        step = definition.steps[pending_index]
        connector = self.connectors.get(step.connector)
        if not connector.requires_confirmation:
            raise WorkflowValidationError(
                f"run_id {run_id!r} is waiting at step_id {step.id!r}, but connector "
                f"{connector.name!r} is not registered with requires_confirmation=True."
            )
        resolved_inputs = self._resolve(step.inputs, record)
        return self._request_confirmation(
            record,
            definition,
            pending_index,
            step.id,
            connector,
            resolved_inputs,
            resumed=True,
        )

    def list_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.store.list_runs(limit)

    def _continue(
        self,
        record: dict[str, Any],
        definition: WorkflowDefinition,
        start_index: int,
    ) -> dict[str, Any]:
        for index in range(start_index, len(definition.steps)):
            step = definition.steps[index]
            try:
                connector = self.connectors.get(step.connector)
                resolved = self._resolve(step.inputs, record)
                if connector.requires_confirmation:
                    return self._request_confirmation(
                        record, definition, index, step.id, connector, resolved
                    )
                output = self._invoke(record, step.id, connector, resolved)
                self._record_step(record, step.id, "completed", output=output)
            except Exception as exc:  # noqa: BLE001 - persist arbitrary connector failures
                self._fail(record, step.id, exc)
                return self.store.get_run(record["run_id"])
        record["status"] = "completed"
        record["completed_at"] = utc_now()
        self._event(record, "run_completed", {})
        self._save(record)
        return self.store.get_run(record["run_id"])

    def _request_confirmation(
        self,
        record: dict[str, Any],
        definition: WorkflowDefinition,
        index: int,
        step_id: str,
        connector: ConnectorSpec,
        resolved_inputs: dict[str, Any],
        *,
        resumed: bool = False,
    ) -> dict[str, Any]:
        if self.gateway is None:
            return self._confirmation_unavailable(
                record,
                step_id,
                "No ActionGateway is configured to request approval.",
            )

        record["status"] = "awaiting_confirmation"
        record["pending_step_id"] = step_id
        record["pending_step_index"] = index
        record["last_resume_error"] = None
        self._record_step(record, step_id, "awaiting_confirmation")
        callback_event = "confirmation_resume_requested" if resumed else "confirmation_requested"
        self._event(
            record,
            callback_event,
            {"step_id": step_id, "connector": connector.name},
        )
        self._save(record)

        def execute_after_confirmation() -> str:
            if self._pending_confirmations.pop(record["run_id"], None) is None:
                return (
                    f"Workflow {definition.id} confirmation for {step_id} is no "
                    "longer pending; no action was repeated."
                )
            try:
                self._event(
                    record,
                    "confirmation_approved",
                    {"step_id": step_id, "connector": connector.name},
                )
                output = self._invoke(record, step_id, connector, resolved_inputs)
                self._record_step(record, step_id, "completed", output=output)
                record["pending_step_id"] = None
                record["pending_step_index"] = None
                record["status"] = "running"
                result = self._continue(record, definition, index + 1)
                return (
                    f"Workflow {definition.id} completed."
                    if result["status"] == "completed"
                    else f"Workflow {definition.id} ended with status {result['status']}."
                )
            except Exception as exc:  # noqa: BLE001 - connector callbacks are an error boundary
                self._pending_confirmations.pop(record["run_id"], None)
                self._fail(record, step_id, exc)
                return f"Workflow {definition.id} failed at {step_id}: {exc}"

        self._pending_confirmations[record["run_id"]] = execute_after_confirmation
        try:
            response = self.gateway.request_confirmed_external(
                f"workflow {definition.id}: {step_id}",
                f"Run connector '{connector.name}' for workflow '{definition.name}'.",
                execute_after_confirmation,
            )
        except Exception as exc:  # noqa: BLE001 - gateway adapters may raise arbitrary failures
            self._pending_confirmations.pop(record["run_id"], None)
            return self._confirmation_unavailable(record, step_id, str(exc))
        status = getattr(response, "status", None)
        if status != "confirmation_pending":
            message = getattr(response, "message", "HUD confirmation was not accepted.")
            self._pending_confirmations.pop(record["run_id"], None)
            return self._confirmation_unavailable(record, step_id, str(message))
        return self.store.get_run(record["run_id"])

    def _confirmation_unavailable(
        self,
        record: dict[str, Any],
        step_id: str,
        message: str,
    ) -> dict[str, Any]:
        record["status"] = "awaiting_confirmation"
        record["last_resume_error"] = str(message)
        self._event(
            record,
            "confirmation_request_unavailable",
            {"step_id": step_id, "error": str(message)},
        )
        self._save(record)
        return self.store.get_run(record["run_id"])

    def _invoke(
        self,
        record: dict[str, Any],
        step_id: str,
        connector: ConnectorSpec,
        inputs: dict[str, Any],
    ) -> Any:
        step = next(item for item in self.store.get_definition(record["workflow_id"]).steps
                    if item.id == step_id)
        attempts = step.attempts if connector.retry_safe else 1
        last_error = None
        for attempt in range(1, attempts + 1):
            step_record = record["steps"].setdefault(step_id, {})
            step_record.update({"status": "running", "attempt": attempt})
            self._event(record, "step_started", {
                "step_id": step_id,
                "connector": connector.name,
                "attempt": attempt,
            })
            self._save(record)
            try:
                output = connector.handler(
                    inputs,
                    {
                        "run_id": record["run_id"],
                        "workflow_id": record["workflow_id"],
                        "runtime_root": str(self.store.root),
                        "inputs": record["inputs"],
                        "steps": {
                            key: value.get("output")
                            for key, value in record["steps"].items()
                            if value.get("status") == "completed"
                        },
                    },
                )
                validate_json_value(
                    output,
                    f"connector '{connector.name}' output",
                )
                return output
            except Exception as exc:  # noqa: BLE001 - connector handlers are an error boundary
                last_error = exc
                self._event(record, "step_attempt_failed", {
                    "step_id": step_id,
                    "attempt": attempt,
                    "error": f"{type(exc).__name__}: {exc}",
                })
                self._save(record)
                if attempt < attempts:
                    time.sleep(step.retry_delay_seconds)
        assert last_error is not None
        raise last_error

    def _resolve(self, value: Any, record: dict[str, Any]) -> Any:
        if isinstance(value, str):
            match = _REFERENCE.fullmatch(value)
            if not match:
                return value
            source, key = match.groups()
            if source == "input":
                if key not in record["inputs"]:
                    raise WorkflowValidationError(
                        f"step input reference {_show_reference(value)} requests missing "
                        f"run input {key!r}; provide it in run 'inputs'. Available keys: "
                        f"{sorted(record['inputs'])!r}."
                    )
                return record["inputs"][key]
            step = record["steps"].get(key)
            if not step or step.get("status") != "completed":
                raise WorkflowValidationError(
                    f"step output reference {_show_reference(value)} is unavailable; "
                    "use '$steps.<earlier_step_id>.output' for a completed earlier step."
                )
            return step.get("output")
        if isinstance(value, str) and value.startswith(("$input", "$steps")):
            raise WorkflowValidationError(
                f"reference value {_show_reference(value)} is malformed; expected "
                "'$input.<input_name>' or '$steps.<step_id>.output' as the entire "
                "string value."
            )
        if isinstance(value, list):
            return [self._resolve(item, record) for item in value]
        if isinstance(value, dict):
            return {key: self._resolve(item, record) for key, item in value.items()}
        return value

    def _record_step(
        self,
        record: dict[str, Any],
        step_id: str,
        status: str,
        *,
        output: Any = None,
    ) -> None:
        step_record = record["steps"].setdefault(step_id, {})
        step_record["status"] = status
        if status == "completed":
            step_record["output"] = output
        step_record["updated_at"] = utc_now()
        self._event(record, "step_" + status, {"step_id": step_id})
        self._save(record)

    def _fail(self, record: dict[str, Any], step_id: str, exc: Exception) -> None:
        detail = f"{type(exc).__name__}: {exc}"
        self._pending_confirmations.pop(record["run_id"], None)
        record["status"] = "failed"
        record["completed_at"] = utc_now()
        record["error"] = {"step_id": step_id, "detail": detail}
        record["pending_step_id"] = None
        record["pending_step_index"] = None
        record["steps"].setdefault(step_id, {}).update(
            {"status": "failed", "error": detail, "updated_at": utc_now()}
        )
        self._event(record, "run_failed", {"step_id": step_id, "error": detail})
        self._save(record)

    def _event(self, record: dict[str, Any], event: str, details: dict[str, Any]) -> None:
        item = {"at": utc_now(), "event": event, **details}
        record["events"].append(item)
        if self.logger:
            self.logger(item)

    def _save(self, record: dict[str, Any]) -> None:
        with self._lock:
            self.store.save_run(record)
