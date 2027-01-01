"""Validated, declarative workflow data structures."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_CONNECTOR = re.compile(r"^[a-z][a-z0-9_.-]{0,95}$")
_STEP_KEYS = {"step_id", "id", "connector", "inputs", "attempts", "retry_delay_seconds"}
_DEFINITION_KEYS = {"workflow_id", "id", "name", "description", "steps"}


def _show(value: Any, limit: int = 160) -> str:
    rendered = repr(value)
    if len(rendered) > limit:
        return rendered[: limit - 3] + "..."
    return rendered


def validate_json_value(value: Any, field: str) -> None:
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if math.isfinite(value):
            return
        raise WorkflowValidationError(
            f"{field} has value {_show(value)}; expected a finite JSON number."
        )
    if isinstance(value, list):
        for index, item in enumerate(value):
            validate_json_value(item, f"{field}[{index}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise WorkflowValidationError(
                    f"{field} has key {_show(key)}; expected object keys to be strings."
                )
            validate_json_value(item, f"{field}.{key}")
        return
    raise WorkflowValidationError(
        f"{field} has value {_show(value)}; expected JSON-compatible "
        "object, array, string, number, boolean, or null."
    )


class WorkflowValidationError(ValueError):
    """Raised when a workflow definition does not meet the schema."""


@dataclass(frozen=True)
class WorkflowStep:
    id: str
    connector: str
    inputs: dict[str, Any] = field(default_factory=dict)
    attempts: int = 1
    retry_delay_seconds: float = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.id,
            "connector": self.connector,
            "inputs": self.inputs,
            "attempts": self.attempts,
            "retry_delay_seconds": self.retry_delay_seconds,
        }

    @classmethod
    def from_dict(cls, value: Any) -> WorkflowStep:
        if not isinstance(value, dict):
            raise WorkflowValidationError(
                f"step value {_show(value)} must be an object with required keys "
                "'step_id' and 'connector'."
            )
        unexpected = sorted(set(value) - _STEP_KEYS)
        if unexpected:
            rejected = {key: value[key] for key in unexpected}
            raise WorkflowValidationError(
                f"step has unexpected field/value(s) {_show(rejected)}; expected keys are "
                "'step_id', 'connector', optional 'inputs', 'attempts', and "
                "'retry_delay_seconds'. Legacy 'id' is accepted instead of 'step_id'."
            )
        raw_step_id = value.get("step_id", value.get("id"))
        if "step_id" in value and "id" in value and value["step_id"] != value["id"]:
            raise WorkflowValidationError(
                f"step fields 'step_id'={_show(value['step_id'])} and "
                f"legacy 'id'={_show(value['id'])} conflict; provide only "
                "'step_id' (or matching values)."
            )
        step_id = raw_step_id.strip() if isinstance(raw_step_id, str) else raw_step_id
        connector_value = value.get("connector")
        connector = (
            connector_value.strip()
            if isinstance(connector_value, str)
            else connector_value
        )
        inputs = value.get("inputs", {})
        attempts = value.get("attempts", 1)
        delay = value.get("retry_delay_seconds", 0)
        if not isinstance(step_id, str) or not _IDENTIFIER.fullmatch(step_id):
            raise WorkflowValidationError(
                f"step field 'step_id' has value {_show(raw_step_id)}; expected a "
                "string of 1-64 characters matching "
                "'^[a-z][a-z0-9_-]{0,63}$' (lowercase letter first, then lowercase "
                "letters, digits, '_' or '-')."
            )
        if not isinstance(connector, str) or not _CONNECTOR.fullmatch(connector):
            raise WorkflowValidationError(
                f"step '{step_id}' field 'connector' has value {_show(connector_value)}; "
                "expected a registered lowercase connector name matching "
                "'^[a-z][a-z0-9_.-]{0,95}$'."
            )
        if not isinstance(inputs, dict):
            raise WorkflowValidationError(
                f"step '{step_id}' field 'inputs' has value {_show(inputs)}; "
                "expected an object/dictionary of connector arguments."
            )
        validate_json_value(inputs, f"step '{step_id}' field 'inputs'")
        if isinstance(attempts, bool) or not isinstance(attempts, int) or not 1 <= attempts <= 5:
            raise WorkflowValidationError(
                f"step '{step_id}' field 'attempts' has value {_show(attempts)}; "
                "expected an integer from 1 to 5."
            )
        if (
            isinstance(delay, bool)
            or not isinstance(delay, (int, float))
            or not 0 <= delay <= 5
        ):
            raise WorkflowValidationError(
                f"step '{step_id}' field 'retry_delay_seconds' has value "
                f"{_show(delay)}; expected a number from 0 to 5 seconds."
            )
        return cls(
            id=step_id,
            connector=connector,
            inputs=inputs,
            attempts=attempts,
            retry_delay_seconds=float(delay),
        )


@dataclass(frozen=True)
class WorkflowDefinition:
    id: str
    name: str
    steps: tuple[WorkflowStep, ...]
    description: str = ""

    def validate(self) -> None:
        if not isinstance(self.id, str) or not _IDENTIFIER.fullmatch(self.id):
            raise WorkflowValidationError(
                f"workflow field 'workflow_id' has value {_show(self.id)}; expected "
                "a string of 1-64 characters matching "
                "'^[a-z][a-z0-9_-]{0,63}$' (lowercase letter first, then lowercase "
                "letters, digits, '_' or '-')."
            )
        if not isinstance(self.name, str) or not self.name.strip():
            raise WorkflowValidationError(
                f"workflow field 'name' has value {_show(self.name)}; expected "
                "non-empty text of at most 120 characters."
            )
        if len(self.name) > 120:
            raise WorkflowValidationError(
                f"workflow field 'name' has value {_show(self.name)}; expected at "
                "most 120 characters."
            )
        if not isinstance(self.description, str) or len(self.description) > 1000:
            raise WorkflowValidationError(
                f"workflow field 'description' has value {_show(self.description)}; "
                "expected text of at most 1000 characters."
            )
        if not 1 <= len(self.steps) <= 100:
            raise WorkflowValidationError(
                f"workflow field 'steps' has {len(self.steps)} entries; expected an "
                "array containing 1-100 step objects."
            )
        ids = [step.id for step in self.steps]
        if len(ids) != len(set(ids)):
            duplicates = sorted({step_id for step_id in ids if ids.count(step_id) > 1})
            raise WorkflowValidationError(
                f"workflow field 'steps' contains duplicate 'step_id' values "
                f"{duplicates!r}; each step_id must be unique."
            )
        try:
            validate_json_value(self.to_dict_unchecked(), "workflow definition")
        except WorkflowValidationError as exc:
            raise WorkflowValidationError(
                f"{exc} Workflow definitions must contain JSON-compatible data only."
            ) from exc

    def to_dict(self) -> dict[str, Any]:
        self.validate()
        return self.to_dict_unchecked()

    def to_dict_unchecked(self) -> dict[str, Any]:
        return {
            "workflow_id": self.id,
            "name": self.name,
            "description": self.description,
            "steps": [step.to_dict() for step in self.steps],
        }

    @classmethod
    def from_dict(cls, value: Any) -> WorkflowDefinition:
        if not isinstance(value, dict):
            raise WorkflowValidationError(
                f"definition value {_show(value)} must be an object with keys "
                "'workflow_id', 'name', and 'steps' (optional 'description')."
            )
        unexpected = sorted(set(value) - _DEFINITION_KEYS)
        if unexpected:
            rejected = {key: value[key] for key in unexpected}
            raise WorkflowValidationError(
                f"definition has unexpected field/value(s) {_show(rejected)}; expected keys "
                "are 'workflow_id', 'name', optional 'description', and 'steps'. "
                "Legacy 'id' is accepted instead of 'workflow_id'."
            )
        raw_workflow_id = value.get("workflow_id", value.get("id"))
        if (
            "workflow_id" in value
            and "id" in value
            and value["workflow_id"] != value["id"]
        ):
            raise WorkflowValidationError(
                f"definition fields 'workflow_id'={_show(value['workflow_id'])} and "
                f"legacy 'id'={_show(value['id'])} conflict; provide only "
                "'workflow_id' (or matching values)."
            )
        steps_value = value.get("steps")
        if not isinstance(steps_value, list):
            raise WorkflowValidationError(
                f"definition field 'steps' has value {_show(steps_value)}; expected "
                "an array of step objects with 'step_id' and 'connector'."
            )
        name = value.get("name")
        description = value.get("description", "")
        definition = cls(
            id=raw_workflow_id.strip() if isinstance(raw_workflow_id, str) else raw_workflow_id,
            name=name,
            description=description,
            steps=tuple(WorkflowStep.from_dict(step) for step in steps_value),
        )
        definition.validate()
        return definition
