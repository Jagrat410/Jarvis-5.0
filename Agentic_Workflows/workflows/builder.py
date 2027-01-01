"""Fluent builder for declarative workflows."""

from __future__ import annotations

from typing import Any

from .definition import WorkflowDefinition, WorkflowStep


class WorkflowBuilder:
    def __init__(self, workflow_id: str, name: str, description: str = "") -> None:
        self.workflow_id = workflow_id
        self.name = name
        self.description = description
        self._steps: list[WorkflowStep] = []

    def add_step(
        self,
        step_id: str,
        connector: str,
        inputs: dict[str, Any] | None = None,
        *,
        attempts: int = 1,
        retry_delay_seconds: float = 0,
    ) -> WorkflowBuilder:
        self._steps.append(
            WorkflowStep.from_dict(
                {
                    "id": step_id,
                    "connector": connector,
                    "inputs": {} if inputs is None else inputs,
                    "attempts": attempts,
                    "retry_delay_seconds": retry_delay_seconds,
                }
            )
        )
        return self

    def build(self) -> WorkflowDefinition:
        definition = WorkflowDefinition(
            id=self.workflow_id,
            name=self.name,
            description=self.description,
            steps=tuple(self._steps),
        )
        definition.validate()
        return definition
